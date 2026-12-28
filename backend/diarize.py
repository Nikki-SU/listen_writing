"""本地说话人识别（声纹）。

**主路径：CAM++ 声纹嵌入**（sherpa-onnx 内置 3D-Speaker CAM++，192 维）。
工业级声纹模型，同一人相似度 0.88–0.94、不同人 0.57–0.67，块结构干净。
实测（2026-12-12，SAPI 合成音频）：
    男女混合 + 长短句差异极大 + 噪声：10/10（MFCC 只有 6/10）
    两个同性别说话人：完全可分

**兜底：MFCC + 基频**（无模型时）。只依赖 numpy + PyAV。
这条路在短句多、同性别时明显不如声纹，所以只作为「模型还没下载」时的
降级方案——至少能给出一个结果，不让功能完全不可用。

关于「过滤短句」：实测 1.5–2 秒的句子 MFCC 不稳，会把聚类中心拉歪。
声纹模型对短句鲁棒得多，但过短的（<1 秒）仍会拖后腿，所以统一设一个
参与聚类的时长下限；不参与的句子最后按声纹距离归到最近的人。
"""

from __future__ import annotations

import os
import numpy as np

SAMPLE_RATE = 16000
FRAME_MS = 25
HOP_MS = 10
N_FFT = 512
N_MELS = 26
N_MFCC = 13

# 参与聚类中心计算的最短句长。低于这个值的句子特征不稳，只在最后按距离归属。
MIN_CLUSTER_MS = 1000

# 说话人数上限。访谈场景 2–3 人，4 已经很宽松。
MAX_SPEAKERS = 4

# 声纹模型文件名与下载信息（CAM++ 中文通用，192 维）
# size / sha256 实测自 hf-mirror 的完整下载（2026-12-12）。
CAMPP_PLUS_FILE = "3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"
CAMPP_PLUS_SIZE = 28281139
CAMPP_PLUS_SHA256 = "e6af4d4c444f3dab01d991bb9b7d5af98eb979e329f6c8880a19d5553561ed25"
CAMPP_PLUS_REPO = "csukuangfj/speaker-embedding-models"


def model_dir():
    """声纹模型存放目录（模型状态检查与下载都用它）。"""
    from pathlib import Path

    from transcriber import DATA_ROOT

    return Path(DATA_ROOT) / "models" / "speaker"


def model_path():
    """声纹模型落盘路径；文件存在才返回。"""
    p = model_dir() / CAMPP_PLUS_FILE
    return p if p.is_file() else None


def remote_file():
    """构造 CAM++ 的下载描述，交给统一的 fetch 流程。"""
    import fetch

    return fetch.RemoteFile(
        name="说话人声纹模型（CAM++）",
        repo=CAMPP_PLUS_REPO,
        filename=CAMPP_PLUS_FILE,
        size=CAMPP_PLUS_SIZE,
        sha256=CAMPP_PLUS_SHA256,
        dest=model_dir() / CAMPP_PLUS_FILE,
        # sherpa-onnx 作者的发布仓库只在 HF 生态，ModelScope 上没有。
        include_modelscope=False,
    )


def ensure_model(on_status=None, on_progress=None, should_stop=None):
    """确保声纹模型在本地；已在就直接返回。复用统一下载器（断点续传+校验）。"""
    existing = model_path()
    if existing:
        return existing
    import fetch as fetch_mod

    try:
        return fetch_mod.fetch(
            remote_file(),
            on_status=on_status,
            on_progress=on_progress,
            should_stop=should_stop,
        )
    except fetch_mod.Cancelled:
        # 统一取消类型，让 main.py 的 except llm.Cancelled 能接住
        import llm

        raise llm.Cancelled() from None


_extractor = None
_extractor_failed = False


def _get_extractor():
    """懒加载 CAM++ extractor。加载失败只记一次，不反复重试。"""
    global _extractor, _extractor_failed
    if _extractor is not None or _extractor_failed:
        return _extractor
    path = model_path()
    if path is None:
        _extractor_failed = True
        return None
    try:
        import sherpa_onnx

        cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(path))
        ext = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
        # dim 是属性不是方法；能读出来说明模型确实加载成功
        if int(ext.dim) <= 0:
            raise RuntimeError("声纹模型维度异常")
        _extractor = ext
        return ext
    except Exception:
        _extractor_failed = True
        return None


def available() -> bool:
    """声纹模型是否可用（决定走主路径还是兜底）。"""
    return _get_extractor() is not None


def assign_speakers(
    audio_path: str,
    sentences: list[dict],
    num_speakers: int | None = None,
    info: dict | None = None,
    on_progress=None,
    should_stop=None,
    on_live=None,
) -> bool:
    """给句子写入 Speaker 1/2/…，返回是否成功完成聚类。

    num_speakers: 用户指定的人数。None = 自动判断。
    info: 传入一个 dict 时，会写入诊断信息（audio_speakers = 整段音频判出的人数）。
    on_live(labels_by_id, active_ids, done_count, total): 每句声纹向量算出后实时回调增量归组标签，
         供正文逐句点亮说话人；最终全局聚类完成后仍以精确聚类结果为准。
    on_progress(frac, message): 0–1 子进度回调，逐步报告解码/加载模型/提取声纹/聚类进度，
         避免界面上进度条长时间停在一个点不动。
    should_stop(): 返回 True 时立即中断并返回 False（不写入半成品标签）。
    """
    import time as _time

    def report(frac: float, text: str) -> None:
        if on_progress:
            on_progress(max(0.0, min(1.0, frac)), text)

    if len(sentences) < 3:
        report(1.0, "不足 3 句，跳过说话人识别")
        return False
    try:
        report(0.0, "正在解码音频…")
        pcm = _load_pcm(audio_path)
        if pcm.size < SAMPLE_RATE:
            return False

        durations = [int(s["end_ms"]) - int(s["start_ms"]) for s in sentences]

        report(0.04, "正在加载声纹模型…")
        ext = _get_extractor()
        total = len(sentences)
        last_emit = [_time.monotonic()]

        def tick(done: int, lo: float, span: float, label: str) -> bool:
            now = _time.monotonic()
            if done == 1 or done == total or now - last_emit[0] >= 0.25:
                last_emit[0] = now
                report(lo + span * (done / total), f"{label}（已完成 {done}/{total} 句）")
            return not (should_stop and should_stop())

        if ext is not None:
            # 并发提取声纹向量：ONNX Runtime 独立 stream 实测线程安全（4 线程 2.25x 加速、向量逐位一致），
            # 避免几百上千句串行等待造成「无意义的慢」。
            from concurrent.futures import ThreadPoolExecutor, as_completed
            workers = max(2, min(4, (os.cpu_count() or 4) // 4 or 2))
            spans = [
                (int(s["start_ms"] * SAMPLE_RATE / 1000), int(s["end_ms"] * SAMPLE_RATE / 1000))
                for s in sentences
            ]
            embs: list = [None] * total
            protos: list = []          # 实时增量原型向量（只用于过程展示，最终由全局聚类校准）
            proto_counts: list[int] = []
            live_labels: dict[int, str] = {}
            last_live_emit = [_time.monotonic()]
            finished_indices: set[int] = set()
            all_indices = [i for i in range(total)]

            def _emit_live(force: bool = False) -> None:
                if on_live is None:
                    return
                now = _time.monotonic()
                if not force and done - (getattr(_emit_live, "_last_done", 0)) < 3 and now - last_live_emit[0] < 0.3:
                    return
                last_live_emit[0] = now
                _emit_live._last_done = done  # type: ignore[attr-defined]
                pending_ids = sorted(set(all_indices) - finished_indices)
                active_ids = [str(sentences[i]["id"]) for i in pending_ids[:workers]]
                labels_by_id = {str(sentences[i]["id"]): lab for i, lab in live_labels.items()}
                try:
                    on_live(labels_by_id, active_ids, done, total)
                except Exception:
                    pass

            pool = ThreadPoolExecutor(max_workers=workers)
            try:
                futs = {pool.submit(_speaker_embedding, ext, pcm[a:b]): idx for idx, (a, b) in enumerate(spans)}
                done = 0
                for fut in as_completed(futs):
                    idx = futs[fut]
                    vec = fut.result()
                    embs[idx] = vec
                    done += 1
                    finished_indices.add(idx)
                    norm = float(np.linalg.norm(vec)) if vec is not None else 0.0
                    if norm > 1e-6:
                        v = vec / norm
                        best_k, best_sim = -1, -1.0
                        for k, p in enumerate(protos):
                            sim = float(np.dot(v, p))
                            if sim > best_sim:
                                best_sim, best_k = sim, k
                        # 增量相似度阈值：与已有说话人原型相近即先归入该人，后续全局聚类再精确校准
                        if best_k >= 0 and best_sim >= 0.62:
                            n_k = proto_counts[best_k]
                            merged = protos[best_k] * n_k + v
                            merged_n = float(np.linalg.norm(merged))
                            protos[best_k] = merged / merged_n if merged_n > 1e-8 else v
                            proto_counts[best_k] = n_k + 1
                            live_labels[idx] = f"Speaker {best_k + 1}"
                        else:
                            protos.append(v)
                            proto_counts.append(1)
                            live_labels[idx] = f"Speaker {len(protos)}"
                    _emit_live(force=(done == total))
                    tick(done, 0.08, 0.68, "提取声纹特征")
            finally:
                pool.shutdown(wait=True)
            # 声纹向量全零说明该句没有有效语音，剔除后再聚类
            valid = [i for i, e in enumerate(embs) if np.linalg.norm(e) > 1e-6]
            if len(valid) < 3:
                return False
            sample_cache: dict = {}
            labels = _cluster_embeddings(
                [embs[i] for i in valid], durations, valid, len(sentences),
                num_speakers, pcm=pcm,
                on_progress=lambda f: report(
                    0.76 + 0.14 * f, f"正在抽样估算说话人数（抽样 {int(f * 100)}%）"
                ),
                should_stop=should_stop,
                sample_cache=sample_cache,
            )
            report(0.91, "正在合并同类声纹（聚类）…")
            if info is not None and num_speakers is None:
                # 记录整段音频判出的人数；直接复用聚类阶段的抽样结果，不重复算一遍
                if "result" in sample_cache:
                    audio_k = sample_cache["result"][0]
                else:
                    audio_k, _ = _count_speakers_by_sampling(
                        pcm,
                        on_progress=lambda f: report(
                            0.9 + 0.08 * f, f"正在估算说话人数（抽样 {int(f * 100)}%）"
                        ),
                        should_stop=should_stop,
                    )
                info["audio_speakers"] = audio_k
        else:
            feats = []
            for i, s in enumerate(sentences, 1):
                start = int(s["start_ms"] * SAMPLE_RATE / 1000)
                end = int(s["end_ms"] * SAMPLE_RATE / 1000)
                feats.append(_sentence_feature(pcm, start, end))
                if not tick(i, 0.08, 0.72, "提取语音特征"):
                    return False
            report(0.84, "正在合并同类特征（聚类）…")
            labels = _cluster_features(feats, durations, num_speakers)

        if should_stop and should_stop():
            return False
        report(0.99, "正在写入发言人标签…")
        names = _label_names(labels)
        for s, label in zip(sentences, labels):
            s["speaker"] = names[int(label)]
        report(1.0, f"说话人识别完成（{len(set(names))} 人）")
        return True
    except Exception:
        # 聚类失败不应影响转写结果，保持未标注状态
        return False


def assign_from_features(
    features: list[np.ndarray],
    durations_ms: list[int] | None = None,
    num_speakers: int | None = None,
) -> list[str]:
    """用已经算好的句级特征在线分配说话人（实时录音每批重跑一次）。"""
    if not features:
        return []
    if len(features) < 3:
        return ["Speaker 1"] * len(features)
    durations = durations_ms or [MIN_CLUSTER_MS] * len(features)
    labels = _cluster_features(features, durations, num_speakers)
    names = _label_names(labels)
    return [names[int(label)] for label in labels]


# ---------------------------------------------------------------------------
# 声纹路径
# ---------------------------------------------------------------------------


def _speaker_embedding(ext, pcm: np.ndarray) -> np.ndarray:
    """算一句音频的声纹向量（已 L2 归一化）。"""
    if pcm.size < int(SAMPLE_RATE * 0.1):
        # 太短算不出有效声纹，返回零向量，后续会被剔除
        return np.zeros(int(ext.dim), dtype=np.float32)
    stream = ext.create_stream()
    stream.accept_waveform(SAMPLE_RATE, pcm.astype(np.float32))
    stream.input_finished()
    vec = np.array(ext.compute(stream), dtype=np.float32)
    norm = float(np.linalg.norm(vec))
    return vec / norm if norm > 1e-6 else np.zeros_like(vec)


def _cluster_embeddings(
    embs: list[np.ndarray],
    durations: list[int],
    valid_idx: list[int],
    total: int,
    num_speakers: int | None,
    pcm: np.ndarray | None = None,
    on_progress=None,
    should_stop=None,
    sample_cache: dict | None = None,
) -> np.ndarray:
    """对声纹向量做余弦聚类，返回与原始 sentences 等长的标签。

    判定人数时优先用**整段音频的均匀取样**，而不是只用句子：
    实测教训（2026-12-12，真实 73.5 分钟访谈）——转写只覆盖前 138 秒时，
    那 138 秒里几乎全是同一个人连续讲话，只用句子级声纹判人数会得出
    「1 个人」；而在整段音频上每 8 秒取样 551 段，k=2 轮廓系数 0.4231，
    两个簇贯穿全程，明显是两个人。样本的代表性比数量更重要。
    """
    n_valid = len(embs)
    X = np.vstack(embs)

    # 参与定中心的句子：时长够长。声纹比 MFCC 鲁棒，但极短句仍会拖累。
    long_pos = [i for i in range(n_valid) if durations[valid_idx[i]] >= MIN_CLUSTER_MS]
    if len(long_pos) < 3:
        long_pos = list(range(n_valid))
    Xc = X[long_pos]

    if num_speakers is not None:
        k = max(1, min(int(num_speakers), MAX_SPEAKERS, len(Xc)))
        if k == 1:
            return np.zeros(total, dtype=int)
        lab_c, _ = _kmeans_cosine(Xc, k)
    else:
        # 先用整段音频的均匀取样判人数（代表性强），失败再退回句子级。
        k = None
        if pcm is not None and len(pcm) > SAMPLE_RATE * 20:
            sample_k, sample_centers = _count_speakers_by_sampling(
                pcm, on_progress=on_progress, should_stop=should_stop,
            )
            if sample_cache is not None:
                sample_cache["result"] = (sample_k, sample_centers)
            if sample_k > 1:
                k = sample_k
        if k is None:
            k, lab_c = _choose_k_cosine(Xc)
        else:
            # 用取样得到的中心，把句子分配过去（比重新聚类更稳）
            lab_c = np.argmax(Xc @ sample_centers.T, axis=1)
        if k == 1:
            return np.zeros(total, dtype=int)

    # 全部有效句子按最近中心归属（短句也参与，只是不定中心）
    centers = np.vstack([
        Xc[[i for i, v in enumerate(lab_c) if int(v) == c]].mean(axis=0)
        for c in sorted(set(int(x) for x in lab_c))
    ])
    centers = centers / (np.linalg.norm(centers, axis=1, keepdims=True) + 1e-9)

    labels_valid = np.argmax(X @ centers.T, axis=1)
    labels = np.zeros(total, dtype=int)
    for pos, orig in enumerate(valid_idx):
        labels[orig] = labels_valid[pos]

    # 完全无效的句子（零向量）按时间就近继承前一句的说话人
    valid_set = set(valid_idx)
    last = 0
    for i in range(total):
        if i in valid_set:
            last = labels[i]
        else:
            labels[i] = last
    return labels


# 整段取样参数：每 STEP 秒取 WIN 秒，避开句子边界，代表整段音频。
SAMPLE_WIN_SEC = 6
SAMPLE_STEP_SEC = 8
SAMPLE_MIN_SEGMENTS = 20


def _count_speakers_by_sampling(pcm: np.ndarray, on_progress=None, should_stop=None):
    """在整段音频上均匀取样判人数。返回 (k, centers)；判不出返回 (1, None)。

    为什么不用句子：句子在时间上分布不均（有人连续说很久），
    取样能覆盖整段，避免「只看前几分钟就下结论」。
    """
    import time as _time

    ext = _get_extractor()
    if ext is None:
        return 1, None

    win = SAMPLE_WIN_SEC * SAMPLE_RATE
    step = SAMPLE_STEP_SEC * SAMPLE_RATE
    positions = list(range(0, max(0, len(pcm) - win + 1), step))
    total_win = max(1, len(positions))
    embs = []
    last_emit = _time.monotonic()
    for i, pos in enumerate(positions, 1):
        e = _speaker_embedding(ext, pcm[pos:pos + win])
        if np.linalg.norm(e) > 1e-6:
            embs.append(e)
        now = _time.monotonic()
        if on_progress and (i == 1 or i == len(positions) or now - last_emit >= 0.25):
            last_emit = now
            on_progress(i / total_win)
        if should_stop and should_stop():
            return 1, None

    if len(embs) < SAMPLE_MIN_SEGMENTS:
        return 1, None

    X = np.vstack(embs)
    k, labels = _choose_k_cosine(X)
    if k == 1:
        return 1, None
    centers = np.vstack([
        X[[i for i, v in enumerate(labels) if int(v) == c]].mean(axis=0)
        for c in sorted(set(int(x) for x in labels))
    ])
    centers = centers / (np.linalg.norm(centers, axis=1, keepdims=True) + 1e-9)
    return k, centers


def _kmeans_cosine(X: np.ndarray, k: int, iters: int = 50) -> tuple[np.ndarray, np.ndarray]:
    """余弦距离 k-means。声纹聚类的标准做法（向量已归一化）。"""
    n = len(X)
    # 确定性初始化：第一个取首句，之后取与已有中心最不相似的
    centers = [X[0]]
    for _ in range(1, k):
        sim = np.max([X @ c for c in centers], axis=0)
        centers.append(X[int(np.argmin(sim))])
    C = np.vstack(centers)
    C = C / (np.linalg.norm(C, axis=1, keepdims=True) + 1e-9)

    labels = np.zeros(n, dtype=int)
    for _ in range(iters):
        new_labels = np.argmax(X @ C.T, axis=1)
        if np.array_equal(new_labels, labels):
            break
        labels = new_labels
        for j in range(k):
            members = X[labels == j]
            if len(members):
                c = members.mean(axis=0)
                C[j] = c / (np.linalg.norm(c) + 1e-9)
    return labels, C


def _choose_k_cosine(X: np.ndarray) -> tuple[int, np.ndarray]:
    """自动判定有几个说话人。

    判定依据（实测，2026-12-12，CAM++ 192 维）：

        场景                         k=2 轮廓系数   结果
        单人 8 句                    —（簇大小 7/1）  1 人 ✓
        男女混合 8 句                0.7809          2 人 ✓
        同性别 10 句（最难）         0.7258          2 人 ✓
        男女混合+长短句差异+噪声     0.2729          2 人 ✓

    两条门槛：
    - **硬门槛**：每个簇至少 2 句。实测 k>=3 时总会冒出一个只有 1 句的簇，
      这是「过度拆分」的典型信号，直接否决。
    - **软门槛**：轮廓系数 >= 0.15。低于这个值说明分得勉强，宁可当一个人。

    注意不要用基频来判人数：自相关在真实语音上会倍频/半频出错
    （女声测出 141Hz、男声测出 196Hz），实测把男女声判反。
    """
    n = len(X)
    max_k = min(MAX_SPEAKERS, n // 2)
    if max_k <= 1:
        return 1, np.zeros(n, dtype=int)

    best = (0.0, 1, np.zeros(n, dtype=int))
    for k in range(2, max_k + 1):
        labels, _ = _kmeans_cosine(X, k)
        counts = np.bincount(labels, minlength=k)
        # 硬门槛：每簇至少 2 句，否则是过度拆分
        if counts.min() < 2:
            continue
        score = _silhouette_cosine(X, labels)
        if score > best[0]:
            best = (score, k, labels)
    # 软门槛：分得勉强就当一个人
    if best[0] < 0.15:
        return 1, np.zeros(n, dtype=int)
    return best[1], best[2]


def _silhouette_cosine(X: np.ndarray, labels: np.ndarray) -> float:
    n = len(X)
    if n > 1500:
        idx = np.random.default_rng(0).choice(n, 1500, replace=False)
        X, labels = X[idx], labels[idx]
        n = 1500
    sim = X @ X.T
    dist = 1.0 - sim
    np.fill_diagonal(dist, 0.0)
    scores = []
    for i in range(n):
        own = labels == labels[i]
        own[i] = False
        if own.sum() == 0:
            continue
        a = dist[i, own].mean()
        others = [o for o in set(int(x) for x in labels) if o != labels[i] and (labels == o).sum() > 0]
        if not others:
            continue
        b = min(dist[i, labels == o].mean() for o in others)
        scores.append((b - a) / max(a, b, 1e-9))
    return float(np.mean(scores)) if scores else 0.0


# ---------------------------------------------------------------------------
# MFCC 兜底路径（无声纹模型时）
# ---------------------------------------------------------------------------


def _cluster_features(
    features: list[np.ndarray],
    durations_ms: list[int],
    num_speakers: int | None,
) -> np.ndarray:
    """MFCC 特征聚类（兜底）。短句不参与定中心。"""
    X = np.vstack(features)
    n = len(X)

    long_idx = [i for i in range(n) if durations_ms[i] >= MIN_CLUSTER_MS]
    if len(long_idx) < 3:
        long_idx = list(range(n))
    Xl = X[long_idx]

    if num_speakers is not None:
        k = max(1, min(int(num_speakers), MAX_SPEAKERS, len(Xl)))
        if k == 1:
            return np.zeros(n, dtype=int)
        lab_l, _ = _kmeans(_standardize(Xl), k)
    else:
        Xs = _standardize(Xl)
        k, lab_l = _choose_k(Xs)
        if k == 1:
            return np.zeros(n, dtype=int)

    labels = np.zeros(n, dtype=int)
    labels[long_idx] = lab_l

    if len(long_idx) < n:
        Xs_all = _standardize(X)
        centers = np.vstack([
            Xs_all[[long_idx[i] for i, v in enumerate(lab_l) if int(v) == c]].mean(axis=0)
            for c in sorted(set(int(x) for x in lab_l))
        ])
        long_set = set(long_idx)
        for i in range(n):
            if i not in long_set:
                d = np.sum((centers - Xs_all[i]) ** 2, axis=1)
                labels[i] = int(np.argmin(d))

    return labels


def _load_pcm(path: str) -> np.ndarray:
    import av

    with av.open(str(path)) as container:
        stream = container.streams.audio[0]
        resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
        chunks = []
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1))
        for out in resampler.resample(None):
            chunks.append(out.to_ndarray().reshape(-1))
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(chunks).astype(np.float32) / 32768.0


def _sentence_feature(pcm: np.ndarray, start: int, end: int) -> np.ndarray:
    start = max(0, start)
    end = min(len(pcm), end)
    segment = pcm[start:end]
    frame_len = int(SAMPLE_RATE * FRAME_MS / 1000)
    hop = int(SAMPLE_RATE * HOP_MS / 1000)
    if len(segment) < frame_len:
        segment = np.pad(segment, (0, frame_len - len(segment)))
    frames = np.lib.stride_tricks.as_strided(
        segment,
        shape=(1 + (len(segment) - frame_len) // hop, frame_len),
        strides=(segment.strides[0] * hop, segment.strides[0]),
    ).copy()
    frames = frames - frames.mean(axis=1, keepdims=True)
    windows = np.hamming(frame_len)
    spec = np.abs(np.fft.rfft(frames * windows, n=N_FFT)) ** 2
    mel = spec @ _mel_filterbank().T
    log_mel = np.log(mel + 1e-10)
    mfcc = log_mel @ _dct_matrix().T
    pitch = _pitch_track(segment)
    if pitch.size == 0:
        pitch_stats = np.zeros(2)
    else:
        pitch_stats = np.array([np.median(pitch), np.std(pitch)])
    return np.concatenate([mfcc.mean(axis=0), mfcc.std(axis=0), pitch_stats])


def _pitch_track(segment: np.ndarray) -> np.ndarray:
    """自相关基频估计。

    注意：这个值只作为 MFCC 特征的一维补充，**不能**单独拿来判男女声。
    实测自相关会倍频/半频出错（女声测出 141Hz、男声测出 196Hz）。
    """
    frame_len = int(SAMPLE_RATE * 0.03)
    hop = int(SAMPLE_RATE * 0.01)
    if len(segment) < frame_len:
        return np.zeros(0)
    count = 1 + (len(segment) - frame_len) // hop
    frames = np.lib.stride_tricks.as_strided(
        segment, shape=(count, frame_len), strides=(segment.strides[0] * hop, segment.strides[0])
    ).copy()
    energy = np.sum(frames ** 2, axis=1)
    keep = frames[energy >= max(np.percentile(energy, 40), 1e-8)]
    if len(keep) == 0:
        return np.zeros(0)
    keep = keep - keep.mean(axis=1, keepdims=True)
    corr = np.fft.irfft(np.abs(np.fft.rfft(keep, n=2 * frame_len)) ** 2, axis=1)[:, :frame_len]
    corr = corr / (corr[:, :1] + 1e-9)
    low, high = int(SAMPLE_RATE / 400), int(SAMPLE_RATE / 60)
    peaks = []
    for row in corr[:, low:high]:
        idx = int(np.argmax(row))
        if row[idx] > 0.3:
            peaks.append(SAMPLE_RATE / (low + idx))
    return np.array(peaks)


def _mel_filterbank() -> np.ndarray:
    def hz_to_mel(f):
        return 2595.0 * np.log10(1.0 + f / 700.0)

    def mel_to_hz(m):
        return 700.0 * (10.0 ** (m / 2595.0) - 1.0)

    low, high = 50.0, SAMPLE_RATE / 2
    mel_points = np.linspace(hz_to_mel(low), hz_to_mel(high), N_MELS + 2)
    hz_points = mel_to_hz(mel_points)
    bins = np.floor((N_FFT + 1) * hz_points / SAMPLE_RATE).astype(int)
    fb = np.zeros((N_MELS, N_FFT // 2 + 1))
    for i in range(1, N_MELS + 1):
        left, center, right = bins[i - 1], bins[i], bins[i + 1]
        center = max(center, left + 1)
        right = max(right, center + 1)
        for j in range(left, min(center, fb.shape[1])):
            fb[i - 1, j] = (j - left) / (center - left)
        for j in range(center, min(right, fb.shape[1])):
            fb[i - 1, j] = (right - j) / (right - center)
    return fb


def _dct_matrix() -> np.ndarray:
    n = N_MELS
    k = N_MFCC
    matrix = np.zeros((k, n))
    for i in range(k):
        scale = np.sqrt(1.0 / n) if i == 0 else np.sqrt(2.0 / n)
        for j in range(n):
            matrix[i, j] = scale * np.cos(np.pi * i * (2 * j + 1) / (2 * n))
    return matrix


def _standardize(X: np.ndarray) -> np.ndarray:
    mean = X.mean(axis=0)
    std = X.std(axis=0) + 1e-6
    return (X - mean) / std


def _choose_k(X: np.ndarray) -> tuple[int, np.ndarray]:
    n = len(X)
    max_k = min(MAX_SPEAKERS, n // 2)
    if max_k <= 1:
        return 1, np.zeros(n, dtype=int)

    best = (0.0, 1, np.zeros(n, dtype=int))
    for k in range(2, max_k + 1):
        labels, _ = _kmeans(X, k)
        counts = np.bincount(labels, minlength=k)
        if counts.min() < max(2, n // 20):
            continue
        score = _silhouette(X, labels)
        if score > best[0]:
            best = (score, k, labels)
    if best[0] < 0.18:
        return 1, np.zeros(n, dtype=int)
    return best[1], best[2]


def _kmeans(X: np.ndarray, k: int, iters: int = 30) -> tuple[np.ndarray, np.ndarray]:
    centers = [X[0]]
    for _ in range(1, k):
        dist = np.min([np.sum((X - c) ** 2, axis=1) for c in centers], axis=0)
        farthest = int(np.argmax(dist))
        centers.append(X[farthest])
    C = np.vstack(centers)
    labels = np.zeros(len(X), dtype=int)
    for _ in range(iters):
        d = ((X[:, None, :] - C[None, :, :]) ** 2).sum(axis=2)
        new_labels = np.argmin(d, axis=1)
        if np.array_equal(new_labels, labels):
            break
        labels = new_labels
        for j in range(k):
            members = X[labels == j]
            if len(members):
                C[j] = members.mean(axis=0)
    return labels, C


def _silhouette(X: np.ndarray, labels: np.ndarray) -> float:
    n = len(X)
    if n > 1500:
        idx = np.random.default_rng(0).choice(n, 1500, replace=False)
        X, labels = X[idx], labels[idx]
        n = 1500
    dist = np.sqrt(((X[:, None, :] - X[None, :, :]) ** 2).sum(axis=2))
    scores = []
    for i in range(n):
        own = labels == labels[i]
        own[i] = False
        if own.sum() == 0:
            continue
        a = dist[i, own].mean()
        b = min(
            dist[i, labels == other].mean()
            for other in set(labels)
            if other != labels[i] and (labels == other).sum() > 0
        )
        scores.append((b - a) / max(a, b, 1e-9))
    return float(np.mean(scores)) if scores else 0.0


def _label_names(labels: np.ndarray) -> dict[int, str]:
    """按首次出现顺序命名：第一个说话的永远是 Speaker 1。"""
    first_seen = {}
    for i, label in enumerate(labels):
        first_seen.setdefault(int(label), i)
    ordered = sorted(first_seen, key=first_seen.get)
    return {label: f"Speaker {rank + 1}" for rank, label in enumerate(ordered)}
