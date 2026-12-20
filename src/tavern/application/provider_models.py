"""Explicit catalogue refreshes, with one durable catalogue per provider."""

import json
import time

import httpx

from tavern.core.async_io import run_io
from tavern.core.cache_policy import API_MODES, endpoint, fingerprint
from tavern.scripting.genai_transport import GenAITransport
from tavern.scripting.http_errors import response_error, upstream_message
from tavern.scripting.reasoning import reasoning_capabilities
from tavern.search.retrieval_config import ApiMode, ModelProfile


def legacy_catalog_keys(document, provider, requested):
    # Old keys contain only hashes. Recover catalogues from the provider's saved
    # role connections and default endpoints without changing those connections.
    connections = {(mode, "") for mode in API_MODES}
    connections.add((requested.api_mode, requested.api_path))
    profiles = [profile for _, _, profile in document.profiles()]
    profiles.extend((document.shared.advisor.model, document.shared.advisor.official_model))
    for profile in profiles:
        if profile is None:
            continue
        saved = (
            profile if profile.provider_id == provider.id else profile.provider_connections.get(provider.id)
        )
        if saved is not None:
            connections.add((saved.api_mode, saved.api_path))
    credential = fingerprint(provider.api_key)
    keys = set()
    for mode, path in connections:
        url = endpoint(provider.base_url, mode, resource="models", api_path=path)
        families = (
            ("openai", "chat_completions", "responses")
            if mode in ("chat_completions", "responses")
            else (mode,)
        )
        keys.update(
            "provider_models:" + fingerprint([provider.id, url, family, credential]) for family in families
        )
    return keys


def register_model_routes(app, store):
    @app.get("/api/settings/reasoning")
    async def reasoning_options(api_mode: ApiMode, model: str = "", official_api: bool = False):
        # This reads local protocol rules only, without refreshing a paid provider.
        return reasoning_capabilities(api_mode, model, official_api=official_api)

    def connection(profile, db=None):
        document = store.settings_document(db=db)
        config = document.shared
        provider = next((p for p in config.providers if p.id == profile.provider_id), None)
        if provider is None:
            raise ValueError("提供商不存在，请先保存设置")
        if provider.auth_mode == "chatgpt_subscription":
            from tavern.chatgpt import API_ROOT

            url = API_ROOT + "/models"
            generation = store.chatgpt.generation(provider.chatgpt_account_id)
            key = "provider_models:" + fingerprint(
                [
                    provider.id,
                    url,
                    "chatgpt_subscription_v2",
                    provider.chatgpt_account_id,
                    generation,
                ]
            )
            return document, provider, url, key, generation
        url = endpoint(
            provider.base_url,
            "responses" if provider.auth_mode == "openai_api_key" else profile.api_mode,
            resource="models",
            api_path="v1" if provider.auth_mode == "openai_api_key" else profile.api_path,
        )
        # Catalogue identity belongs to the provider; the requesting role still
        # controls the protocol/path used for an explicit refresh. v2 keeps old
        # connection-specific entries intact while adopting their latest list.
        key = "provider_models:v2:" + fingerprint(
            [provider.id, provider.base_url, fingerprint(provider.api_key)]
            + ([provider.auth_mode] if provider.auth_mode == "openai_api_key" else [])
        )
        return document, provider, url, key, None

    @app.get("/api/settings/models")
    def cached_models(provider_id: str, api_mode: ApiMode = "chat_completions", api_path: str = ""):
        profile = ModelProfile(provider_id=provider_id, api_mode=api_mode, api_path=api_path)
        document, provider, _, key, generation = connection(profile)
        with store.connection() as db:
            row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            if row is None and provider.auth_mode == "api_key":
                old_keys = legacy_catalog_keys(document, provider, profile)
                placeholders = ",".join("?" for _ in old_keys)
                rows = db.execute(
                    f"SELECT value FROM meta WHERE key IN ({placeholders})", tuple(old_keys)
                ).fetchall()
                if rows:
                    row = max(rows, key=lambda item: json.loads(item[0]).get("updated_at") or 0)
                    # An explicit refresh can win while legacy entries are being read.
                    if not db.execute(
                        "INSERT OR IGNORE INTO meta(key,value) VALUES (?,?)", (key, row[0])
                    ).rowcount:
                        row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        result = json.loads(row[0]) if row else {"models": [], "updated_at": None}
        if provider.auth_mode == "chatgpt_subscription" and row:
            store.chatgpt.remember_models(
                provider.chatgpt_account_id,
                generation,
                result.get("model_details", []),
            )
        return result

    def save_catalog(profile, key, result, changed):
        encoded = json.dumps(result, ensure_ascii=False)
        with store.connection() as db:
            # Recheck after acquiring the writer. Settings can change while a
            # catalogue download or a concurrent long transaction is in flight.
            db.execute("BEGIN IMMEDIATE")
            if connection(profile, db)[3] != key:
                raise ValueError(changed)
            db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (key, encoded))

    @app.post("/api/settings/models")
    async def refresh_models(profile: ModelProfile, media: bool = False):
        document, provider, url, key, _ = await run_io(connection, profile)
        config = document.shared
        if media:
            from tavern.media.transport import api_root

            if provider.auth_mode == "chatgpt_subscription":
                raise ValueError("媒体服务需要 API Key 连接")
            # Media profiles use the literal API prefix, including an empty one for /models.
            url = api_root({"base_url": provider.base_url, "api_path": profile.api_path}) + "/models"
        if provider.auth_mode == "chatgpt_subscription":
            result = await subscription_models(store.chatgpt, provider, url)
            await run_io(save_catalog, profile, key, result, "ChatGPT 账号已改变，请重新更新模型列表")
            return result
        mode = "responses" if provider.auth_mode == "openai_api_key" else profile.api_mode
        headers = (
            (
                {"x-api-key": provider.api_key, "anthropic-version": "2023-06-01"}
                if mode == "anthropic"
                else {"Authorization": f"Bearer {provider.api_key}"}
            )
            if provider.api_key
            else {}
        )
        proxy = (config.network.proxy or None) if config.network.api_proxy and provider.use_proxy else None
        try:
            async with httpx.AsyncClient(proxy=proxy, trust_env=False, timeout=30) as client:
                if mode == "gemini" and (media or not provider.api_key and provider.is_loopback):
                    if not provider.api_key and not provider.is_loopback:
                        raise ValueError("远程 Google GenAI 连接需要 API Key")
                    payload = await gemini_http_models(client, url, provider.api_key)
                elif mode == "gemini":
                    if not provider.api_key:
                        raise ValueError("远程 Google GenAI 连接需要 API Key")
                    sdk = GenAITransport(provider.base_url, profile.api_path, provider.api_key, client)
                    try:
                        names = await sdk.list_models()
                        payload = {"models": [{"name": name} for name in names]}
                    finally:
                        await sdk.close()
                else:
                    response = await client.get(url, headers=headers)
                    response.raise_for_status()
                    payload = response.json()
            if isinstance(payload, dict) and payload.get("error"):
                raise ValueError(upstream_message("获取模型列表失败", payload, secret=provider.api_key))
            data = (
                payload.get("models" if mode == "gemini" else "data") if isinstance(payload, dict) else None
            )
            if not isinstance(data, list):
                raise ValueError("模型接口未返回有效的模型列表")
            field = "name" if mode == "gemini" else "id"
            result = {
                "models": sorted(
                    {
                        m[field].removeprefix("models/")
                        for m in data
                        if isinstance(m, dict) and isinstance(m.get(field), str) and m[field]
                    }
                ),
                "updated_at": time.time(),
            }
        except httpx.HTTPStatusError as error:
            raise ValueError(
                "获取模型列表失败：" + str(response_error(error.response, provider.api_key))
            ) from None
        except httpx.RequestError:
            raise ValueError("无法连接模型接口，请检查地址、代理和网络") from None
        except json.JSONDecodeError:
            raise ValueError("模型接口未返回有效的 JSON") from None
        # Only a successful refresh replaces the previous list (including an empty list).
        await run_io(save_catalog, profile, key, result, "供应商连接已改变，请重新更新模型列表")
        return result


async def gemini_http_models(client, url, key):
    models, params = [], {"pageSize": 1000}
    for _ in range(100):
        response = await client.get(url, params=params, headers={"x-goog-api-key": key} if key else {})
        response.raise_for_status()
        page = response.json()
        if not isinstance(page, dict) or page.get("error") or not isinstance(page.get("models"), list):
            raise ValueError(upstream_message("模型接口未返回有效的模型列表", page, secret=key))
        models.extend(page["models"])
        if len(models) > 10000:
            break
        token = page.get("nextPageToken")
        if not token:
            return {"models": models}
        params["pageToken"] = token
    raise ValueError("模型列表超过 100 页或 10000 项，未更新本地列表")


async def subscription_models(accounts, provider, url):
    from tavern.chatgpt.errors import ChatGPTError, response_error
    from tavern.chatgpt.models import model_details

    account = await accounts.access(provider.chatgpt_account_id, use_proxy=provider.use_proxy)
    owner = accounts.attach(provider.chatgpt_account_id, account["generation"])
    token = account["tokens"]["access_token"]
    try:
        async with accounts.client(provider.use_proxy) as client:
            response = await client.get(url, headers={"Authorization": "Bearer " + token})
            try:
                payload = response.json()
            except ValueError:
                payload = {"detail": response.text}
            if response.status_code != 200:
                raise response_error(
                    payload, response.status_code, response.headers.get("x-request-id"), secrets=(token,)
                )
        accounts.require_account(provider.chatgpt_account_id, account["generation"])
        if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
            raise ChatGPTError("SIWC 未返回有效模型目录", code="invalid_model_catalog")
        choices = []
        for item in payload["models"]:
            if (
                isinstance(item, dict)
                and item.get("visibility") == "list"
                and isinstance(item.get("slug"), str)
                and item["slug"]
                and item["slug"] not in [choice["id"] for choice in choices]
            ):
                choices.append(model_details(item))
        accounts.remember_models(provider.chatgpt_account_id, account["generation"], choices)
        return {
            "models": [item["id"] for item in choices],
            "model_details": choices,
            "updated_at": time.time(),
        }
    except httpx.HTTPError:
        raise ChatGPTError("无法连接 SIWC 模型目录，请检查网络设置", code="catalog_unavailable") from None
    finally:
        accounts.detach(provider.chatgpt_account_id, owner)
