"""Bounded CUDA worker host. Only explicit download/warmup jobs may load models."""

import asyncio
import fnmatch
import gc
import json
import multiprocessing as mp
import os
import threading
import time
import uuid
from importlib.util import find_spec
from pathlib import Path

from tavern.android.platform import is_android
from tavern.character.cards import lore_title
from tavern.core.async_io import run_io, settled_call
from tavern.search.retrieval import digest

PURPOSES = ("embedding", "reranker")
GGUF_UNSUPPORTED = "此平台使用 CUDA 模型；Q8_0 GGUF 目前只在 Android 上运行"


def _load(torch, root, purpose, config):
    if config["quantization"] == "q8_0":
        raise ValueError(GGUF_UNSUPPORTED)
    from transformers import AutoModel, AutoModelForCausalLM, AutoTokenizer

    if not torch.cuda.is_available():
        raise RuntimeError("CUDA 不可用；请安装 CUDA 版 PyTorch 并检查显卡驱动")
    device = config["device"]
    int8 = config.get("quantization", "none") == "int8"
    if int8 and any(find_spec(package) is None for package in ("bitsandbytes", "accelerate")):
        raise RuntimeError("INT8 需要 bitsandbytes 和 accelerate；请安装项目的 retrieval 可选依赖")
    free, _ = torch.cuda.mem_get_info(device)
    # Startup headroom only; inference also depends on batch size and sequence length.
    required_gib = (5 if int8 else 9) if config["model"].endswith("4B") else (1.5 if int8 else 2)
    required = int(required_gib * 1024**3)
    if free < required:
        hint = "请选择 0.6B 或释放其他 GPU 应用" if int8 else "请启用 INT8、选择 0.6B 或释放其他 GPU 应用"
        raise RuntimeError(f"空闲显存不足（预热至少需要 {required_gib:g} GiB）；{hint}")
    path = str(Path(root) / digest([config["model"], config["revision"]]))
    tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True, padding_side="left")
    cls = AutoModel if purpose == "embedding" else AutoModelForCausalLM
    if int8:
        from transformers import BitsAndBytesConfig

        quantization = BitsAndBytesConfig(
            load_in_8bit=True,
            llm_int8_threshold=6.0,
            llm_int8_enable_fp32_cpu_offload=False,
            llm_int8_skip_modules=["lm_head"],
        )
        # Load directly on CUDA; moving an INT8 model afterward can invalidate its quantized state.
        model = cls.from_pretrained(
            path,
            local_files_only=True,
            dtype=torch.float16,
            device_map={"": device},
            quantization_config=quantization,
        ).eval()
    else:
        model = cls.from_pretrained(path, local_files_only=True, dtype=torch.bfloat16).to(device).eval()
    return tokenizer, model


def _infer(torch, tokenizer, model, config, request):
    device = config["device"]
    action, data = request["action"], request["data"]
    instruction = request["instruction_prompt"]
    results = []
    batch_size = config["batch_size"]
    # Peak statistics are per device, so they also cover the sibling model's concurrent work.
    torch.cuda.reset_peak_memory_stats(device)
    with torch.inference_mode():
        if action == "embed":
            texts = [f"Instruct: {instruction}\nQuery: {t}" if request.get("query") else t for t in data]
            for offset in range(0, len(texts), batch_size):
                inputs = tokenizer(
                    texts[offset : offset + batch_size],
                    padding=True,
                    truncation=True,
                    max_length=4096,
                    return_tensors="pt",
                ).to(device)
                output = model(**inputs, use_cache=False).last_hidden_state[:, -1]
                output = torch.nn.functional.normalize(output[:, : config["dimensions"]].float(), dim=1)
                results.extend(output.cpu().tolist())
        elif action == "index":
            size, overlap = request["chunk_tokens"], request["chunk_overlap"]
            for entry in data:
                title = " ".join(
                    [
                        lore_title(entry) if request["title_in_retrieval"] else "",
                        *entry.get("keys", []),
                    ]
                )
                title_ids = tokenizer.encode(title, add_special_tokens=False)[: size // 4]
                ids = tokenizer.encode(entry["content"], add_special_tokens=False)
                capacity = size - len(title_ids)
                stride = max(1, capacity - overlap)
                texts = [
                    tokenizer.decode(title_ids + ids[start : start + capacity])
                    for start in range(0, max(1, len(ids)), stride)
                ]
                vectors = []
                for offset in range(0, len(texts), batch_size):
                    inputs = tokenizer(
                        texts[offset : offset + batch_size],
                        padding=True,
                        truncation=True,
                        max_length=size,
                        return_tensors="pt",
                    ).to(device)
                    output = model(**inputs, use_cache=False).last_hidden_state[:, -1]
                    vectors.extend(
                        torch.nn.functional.normalize(output[:, : config["dimensions"]].float(), dim=1)
                        .cpu()
                        .tolist()
                    )
                results.append({"fragments": texts, "vectors": vectors})
        elif action == "rerank":
            prefix = "<|im_start|>system\n" + request["reranker_prompt"] + "<|im_end|>\n<|im_start|>user\n"
            suffix = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
            yes, no = tokenizer.convert_tokens_to_ids("yes"), tokenizer.convert_tokens_to_ids("no")
            for query, document in data:
                if isinstance(document, list):
                    fragments = document
                else:
                    ids = tokenizer.encode(document, add_special_tokens=False)
                    size = request["chunk_tokens"]
                    fragments = [
                        tokenizer.decode(ids[i : i + size])
                        for i in range(0, max(1, len(ids)), size - request["chunk_overlap"])
                    ]
                    from tavern.search.retrieval import grams

                    qgrams = set(grams(query))
                    fragments.sort(key=lambda t: -len(qgrams & set(grams(t))))
                texts = [
                    prefix + f"<Instruct>: {instruction}\n<Query>: {query}\n<Document>: {text}" + suffix
                    for text in fragments[: request["rerank_fragments"]]
                ]
                fragment_scores = []
                for offset in range(0, len(texts), batch_size):
                    inputs = tokenizer(
                        texts[offset : offset + batch_size],
                        padding=True,
                        truncation=True,
                        max_length=4096,
                        return_tensors="pt",
                    ).to(device)
                    # Reranking needs only the final yes/no logits, not a full sequence or KV cache.
                    logits = (
                        model(**inputs, use_cache=False, logits_to_keep=1).logits[:, -1, [no, yes]].float()
                    )
                    fragment_scores.append(float(torch.softmax(logits, dim=1)[:, 1].max().cpu()))
                results.append(max(fragment_scores))
        else:
            raise ValueError("无效推理操作")
    return results


def _metrics(torch, device):
    return {
        "device": torch.cuda.get_device_name(device),
        "allocated_bytes": torch.cuda.memory_allocated(device),
        "reserved_bytes": torch.cuda.memory_reserved(device),
    }


def _serve(pipe, root, purpose):
    model = tokenizer = config = None
    try:
        while True:
            request = pipe.recv()
            try:
                import torch

                if request["action"] in ("load", "unload"):
                    # Release the previous weights before the VRAM headroom check of a replacement.
                    model = tokenizer = None
                    gc.collect()
                    torch.cuda.empty_cache()
                    if request["action"] == "unload":
                        pipe.send({"result": None})
                        continue
                    config = request["config"]
                    tokenizer, model = _load(torch, root, purpose, config)
                    pipe.send({"ready": True, "metrics": _metrics(torch, config["device"])})
                    continue
                results = _infer(torch, tokenizer, model, config, request)
                device = config["device"]
                pipe.send(
                    {
                        "result": results,
                        "metrics": {
                            **_metrics(torch, device),
                            "peak_allocated_bytes": torch.cuda.max_memory_allocated(device),
                            "peak_reserved_bytes": torch.cuda.max_memory_reserved(device),
                        },
                    }
                )
            except Exception as error:
                # Drop only this purpose's model; the sibling thread and the shared CUDA runtime stay up.
                model = tokenizer = None
                gc.collect()
                pipe.send({"error": str(error)})
    except (EOFError, BrokenPipeError, OSError):
        pass
    finally:
        pipe.close()


def _host(pipes, root):
    """Serve every purpose from one process so PyTorch/CUDA host memory (~1.2 GiB) is paid once."""
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    # One thread per purpose keeps embedding and reranking independent; CUDA kernels release the GIL.
    threads = [threading.Thread(target=_serve, args=(pipe, root, purpose)) for purpose, pipe in pipes.items()]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def _download(pipe, root, config, network):
    try:
        os.environ["HF_HUB_DISABLE_XET"] = "1"
        proxy = network["proxy"] if network["hf_proxy"] else ""
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            os.environ[key] = proxy
        from huggingface_hub import HfApi, snapshot_download

        info = HfApi().model_info(config["model"], revision=config["revision"], files_metadata=True)
        revision = info.sha
        patterns = ["*.json", "*.safetensors", "*.txt", "*.model", "*.tiktoken"]
        total = sum(
            file.size or 0
            for file in info.siblings
            if any(fnmatch.fnmatch(file.rfilename, pattern) for pattern in patterns)
        )
        pipe.send({"total_bytes": total, "phase": "downloading"})
        target = Path(root) / digest([config["model"], config["revision"]])
        snapshot_download(config["model"], revision=revision, local_dir=target, allow_patterns=patterns)
        (target / "tavern-ready.json").write_text(json.dumps({"revision": revision}), encoding="utf-8")
        pipe.send({"result": {"revision": revision}})
    except BaseException as error:
        pipe.send({"error": str(error)})
    finally:
        pipe.close()


class WorkerError(RuntimeError):
    """A purpose thread reported a failure and already dropped its model."""


class LocalModelManager:
    def __init__(self, store):
        self.store = store
        self.startup_id = str(uuid.uuid4())
        self.root = store.root / "models"
        # One spawned process hosts both purposes: (process, {purpose: pipe}).
        self.host = None
        self.loaded = {}
        self.locks = {name: asyncio.Lock() for name in PURPOSES}
        self.warmup_lock = asyncio.Lock()
        self.jobs = {}
        self.tasks = {}
        self.indexing: dict[str, set[str]] = {}
        self._index_step = asyncio.Lock()
        self.ready = set()
        self.metrics = {}

    async def initialize(self):
        """Platform capability discovery; desktop CUDA remains lazy until warmup."""

    def path(self, config):
        return self.root / digest([config.model, config.revision])

    def revision(self, settings):
        manifest = self.path(settings.local_models.embedding) / "tavern-ready.json"
        return json.loads(manifest.read_text("utf-8"))["revision"] if manifest.exists() else "unavailable"

    async def import_model(self, purpose, stream, settings, *, size=None):
        raise ValueError("此平台请通过下载功能准备 CUDA 模型")

    @property
    def available(self) -> bool:
        # Desktop advertises support before the first CUDA warmup.
        return True

    def status(self, settings):
        result = {}
        for purpose in PURPOSES:
            config = getattr(settings.local_models, purpose)
            result[purpose] = {
                "downloaded": (self.path(config) / "tavern-ready.json").exists(),
                "ready": bool(
                    purpose in self.ready
                    and self.host
                    and self.host[0].is_alive()
                    and self.loaded.get(purpose) == digest(config.model_dump())
                ),
                "model": config.model,
                "quantization": config.quantization,
            }
        return {
            "startup_id": self.startup_id,
            "platform": "cuda",
            "available": self.available,
            "reason": "",
            "models": result,
            "jobs": list(self.jobs.values())[-30:],
            "metrics": self.metrics,
        }

    def start_host(self):
        if self.host and self.host[0].is_alive():
            return
        self.stop_host(self.host)
        context = mp.get_context("spawn")
        pipes, children = {}, {}
        for purpose in PURPOSES:
            pipes[purpose], children[purpose] = context.Pipe()
        process = context.Process(target=_host, args=(children, str(self.root)), daemon=True)
        process.start()
        for child in children.values():
            child.close()
        self.host = (process, pipes)

    def stop_host(self, host):
        # A stuck CUDA call cannot be interrupted per thread, so both models stop together.
        # Only the host that failed is cleared; a replacement started meanwhile stays.
        if host is None:
            return
        process, pipes = host
        if process.is_alive():
            process.terminate()
        process.join(timeout=1)
        for pipe in pipes.values():
            pipe.close()
        if self.host is host:
            self.host = None
            self.loaded.clear()
            self.ready.clear()

    async def receive(self, process, pipe, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pipe.poll():
                value = pipe.recv()
                if "error" in value:
                    raise WorkerError(value["error"])
                return value
            if not process.is_alive():
                raise RuntimeError("本地推理进程已退出；两个本地模型都需要重新预热")
            await asyncio.sleep(0.01)
        raise TimeoutError("本地推理超时；本地模型进程已终止，两个本地模型都需要重新预热")

    async def request(self, purpose, payload, timeout):
        host = self.host
        process, pipes = host
        try:
            pipes[purpose].send(payload)
            return await self.receive(process, pipes[purpose], timeout)
        except WorkerError:
            self.ready.discard(purpose)
            self.loaded.pop(purpose, None)
            raise
        except BaseException:
            # Timeout, exit or cancellation leaves a reply in flight; only a fresh host is in sync.
            self.stop_host(host)
            raise

    async def unload(self, purpose):
        if purpose not in self.loaded:
            return
        if not self.host[0].is_alive():
            self.stop_host(self.host)
            return
        async with self.locks[purpose]:
            self.ready.discard(purpose)
            self.loaded.pop(purpose)
            await self.request(purpose, {"action": "unload"}, 10)

    async def warmup(self, purpose, settings):
        # Transformers temporarily patches process-wide parameter registration and dtype.
        # Queue loads before sending them to the host, so waiting does not consume its timeout
        # or block inference on the other purpose while that purpose's warmup is still queued.
        async with self.warmup_lock, self.locks[purpose]:
            if any(
                job["kind"] == "download:" + purpose and job["status"] in ("queued", "running")
                for job in self.jobs.values()
            ):
                raise ValueError("模型仍在下载，请完成后再预热")
            config = getattr(settings.local_models, purpose)
            if not (self.path(config) / "tavern-ready.json").exists():
                raise ValueError("模型未下载，请先下载再预热")
            self.ready.discard(purpose)
            self.loaded.pop(purpose, None)
            self.start_host()
            response = await self.request(purpose, {"action": "load", "config": config.model_dump()}, 180)
            self.metrics[purpose] = response.get("metrics", {})
            self.loaded[purpose] = digest(config.model_dump())
            self.ready.add(purpose)

    async def infer(self, purpose, action, data, settings, *, timeout, query=False):
        if self.locks[purpose].locked():
            raise RuntimeError("本地模型忙，已跳过本次推理以避免排队延迟")
        async with self.locks[purpose]:
            config = getattr(settings.local_models, purpose)
            if purpose not in self.ready or self.loaded.get(purpose) != digest(config.model_dump()):
                raise RuntimeError("模型尚未预热或配置已改变")
            response = await self.request(
                purpose,
                {
                    "action": action,
                    "data": data,
                    "query": query,
                    "instruction_prompt": settings.local_models.instruction_prompt,
                    "reranker_prompt": settings.local_models.reranker_prompt,
                    "chunk_tokens": settings.retrieval.chunk_tokens,
                    "chunk_overlap": settings.retrieval.chunk_overlap,
                    "title_in_retrieval": settings.retrieval.title_in_retrieval,
                    "rerank_fragments": settings.local_models.rerank_fragments,
                },
                timeout,
            )
            self.metrics[purpose] = response.get("metrics", {})
            return response["result"]

    def job(self, kind, action):
        # Keep the last 30 completed jobs for inspection, without retaining task
        # results and closures for the lifetime of the server.
        completed = [jid for jid, task in self.tasks.items() if task.done()]
        for old in completed[:-30]:
            self.tasks.pop(old, None)
            self.jobs.pop(old, None)
        for jid, task in self.tasks.items():
            if not task.done() and self.jobs[jid]["kind"] == kind and kind != "index":
                return self.jobs[jid]
        if sum(not task.done() for task in self.tasks.values()) >= 8:
            raise ValueError("后台任务队列已满，请等待现有任务完成")
        jid = uuid.uuid4().hex
        record = self.jobs[jid] = {"id": jid, "kind": kind, "status": "queued", "progress": 0}

        async def run():
            record["status"] = "running"
            try:
                await action(record)
                record.update(status="complete", progress=1)
            except asyncio.CancelledError:
                record["status"] = "cancelled"
            except Exception as error:
                record.update(status="error", error=str(error))

        def settle_cancelled(task):
            # Immediate cancellation can prevent the coroutine's first step.
            if task.cancelled():
                record["status"] = "cancelled"

        self.tasks[jid] = asyncio.create_task(run())
        self.tasks[jid].add_done_callback(settle_cancelled)
        return record

    def download(self, purpose, settings):
        # An Android backup can carry a GGUF choice; its repository holds no CUDA weights.
        if getattr(settings.local_models, purpose).quantization == "q8_0":
            raise ValueError(GGUF_UNSUPPORTED)

        async def run(record):
            config = getattr(settings.local_models, purpose)
            manifest = self.path(config) / "tavern-ready.json"
            if manifest.exists():
                record.update(phase="cached", **json.loads(manifest.read_text("utf-8")))
                return
            if self.locks[purpose].locked():
                raise ValueError("模型正在运行，请稍后重新下载")
            await self.unload(purpose)
            parent, child = mp.get_context("spawn").Pipe()
            process = mp.get_context("spawn").Process(
                target=_download,
                args=(child, str(self.root), config.model_dump(), settings.network.model_dump()),
                daemon=True,
            )
            process.start()
            child.close()
            try:
                record["phase"] = "metadata"
                started = time.monotonic()
                initial_bytes = None
                while True:
                    while parent.poll():
                        result = parent.recv()
                        if "error" in result:
                            raise RuntimeError(result["error"])
                        if "result" in result:
                            record.update(result["result"], phase="complete")
                            if record.get("total_bytes"):
                                record["downloaded_bytes"] = record["total_bytes"]
                            return
                        record.update(result)
                    folder = self.path(config)
                    downloaded = 0
                    for path in folder.rglob("*"):
                        try:
                            if path.is_file() and (
                                ".cache" not in path.parts or path.suffix == ".incomplete"
                            ):
                                downloaded += path.stat().st_size
                        except FileNotFoundError:
                            pass  # HF atomically renames completed temporary files.
                    record["downloaded_bytes"] = downloaded
                    if initial_bytes is None:
                        initial_bytes = downloaded
                    record["bytes_per_second"] = max(0, downloaded - initial_bytes) / max(
                        0.5, time.monotonic() - started
                    )
                    if record.get("total_bytes"):
                        record["progress"] = min(0.99, downloaded / record["total_bytes"])
                    if not process.is_alive() and not parent.poll():
                        raise RuntimeError("模型下载进程已退出")
                    await asyncio.sleep(0.5)
            finally:
                if process.is_alive():
                    process.terminate()
                process.join(timeout=1)
                parent.close()

        return self.job("download:" + purpose, run)

    def _store_vectors(self, key: str, value: dict) -> None:
        payload = json.dumps(value)
        with self.store.connection() as db:
            db.execute("INSERT OR IGNORE INTO retrieval_vectors VALUES (?,?)", (key, payload))

    def _indexed(self, keys: list[str]) -> set[str]:
        with self.store.connection() as db:
            return {
                row[0]
                for row in db.execute(
                    "SELECT v.key FROM json_each(?) ids CROSS JOIN retrieval_vectors v ON v.key=ids.value",
                    (json.dumps(keys),),
                )
            }

    def schedule_index(self, engine, missing, settings):
        keys = [k for k, _ in missing]
        key = digest(keys)
        if key in self.indexing or not self.status(settings)["models"]["embedding"]["ready"]:
            return

        pending = set(keys)

        async def build(cache_key, entry):
            if cache_key not in pending:
                return False
            # Only index builders share this lock. Foreground inference can
            # still use the model while another job publishes a row.
            async with self._index_step:
                if cache_key not in pending:
                    return False
                while self.locks["embedding"].locked():
                    await asyncio.sleep(0.05)
                value = await self.infer(
                    "embedding", "index", [entry], settings, timeout=settings.retrieval.index_timeout
                )
                _, cancelled = await settled_call(self._store_vectors, cache_key, value[0])
                # Share only committed work, even if the original job was
                # stopped mid-write. A failed write leaves the key pending.
                for outstanding in self.indexing.values():
                    outstanding.discard(cache_key)
                engine.cache.clear()
                if cancelled is not None:
                    raise cancelled
                return True

        async def run(record):
            record.update(total_entries=len(missing), completed_entries=0, phase="indexing")
            pending.difference_update(await run_io(self._indexed, keys))
            for i, (cache_key, entry) in enumerate(missing):
                record.update(
                    current_entry=lore_title(entry) or entry["id"],
                    entry_started_at=time.time(),
                )
                built = await build(cache_key, entry)
                record.update(
                    progress=(i + 1) / len(missing),
                    completed_entries=i + 1,
                    last_entry_seconds=round(time.time() - record["entry_started_at"], 2),
                )
                if i + 1 < len(missing):
                    # Give foreground inference a turn after using the model.
                    await asyncio.sleep(0.05 if built else 0)

        job = self.job("index", run)
        self.indexing[key] = pending
        self.tasks[job["id"]].add_done_callback(lambda _: self.indexing.pop(key, None))
        return job

    async def close(self):
        for task in self.tasks.values():
            task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)
        self.stop_host(self.host)


def create_local_model_manager(store):
    if is_android():
        from tavern.android.local_models import AndroidLocalModelManager

        return AndroidLocalModelManager(store)
    return LocalModelManager(store)
