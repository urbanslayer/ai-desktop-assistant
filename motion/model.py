"""MoMask engine — lazy load, one generation at a time (caller's lock).

Heavy deps (torch, clip) live only in the Docker image; importing this
module without them fails fast with a clear message. Paths via env:
  MOMASK_DIR    pinned git clone of momask-codes (default /app/momask)
  MOMASK_CKPTS  checkpoints dir with t2m/ weights    (default /app/checkpoints)
"""
from __future__ import annotations

import os
import sys
import time
from os.path import join as pjoin

import numpy as np

MOMASK_PIN = "94a6636c9c463b7a9414c3401a6f1b67e6c51824"
MOMASK_DIR = os.environ.get("MOMASK_DIR", "/app/momask")
MOMASK_CKPTS = os.environ.get("MOMASK_CKPTS", "/app/checkpoints")
TRANSFORMER_DIR = "t2m_nlayer8_nhead6_ld384_ff1024_cdp0.1_rvq6ns"
FPS = 20
MIN_SECONDS, MAX_SECONDS = 1.0, 8.0

# generation knobs (authors' HF Space uses ~50 steps / cond 6; defaults 18/4)
T_STEPS = int(os.environ.get("MOMASK_TSTEPS", "50"))
COND = float(os.environ.get("MOMASK_COND", "6.0"))
RES_COND = 5.0


class ModelNotLoaded(RuntimeError):
    pass


def _load_ckpt(path: str, device):
    """Authors' checkpoint loader: weights_only=True whenever possible;
    their training tars sometimes embed opt/writer namespaces, so fall back
    to weights_only=False for exactly those files (they are the official
    MoMask releases, not third-party mirrors)."""
    import torch
    try:
        return torch.load(path, map_location=device, weights_only=True)
    except Exception:
        return torch.load(path, map_location=device, weights_only=False)


class MoMaskEngine:
    def __init__(self) -> None:
        self.device = None
        self._m = None

    @property
    def loaded(self) -> bool:
        return self._m is not None

    def load(self, prefer: str = "cuda"):
        if self._m is not None:
            return self._m
        if not os.path.isdir(pjoin(MOMASK_DIR, "models")):
            raise RuntimeError(f"momask source not found at {MOMASK_DIR}")
        if MOMASK_DIR not in sys.path:
            sys.path.insert(0, MOMASK_DIR)
        import torch
        from utils.get_opt import get_opt
        from models.vq.model import RVQVAE, LengthEstimator
        from models.mask_transformer.transformer import MaskTransformer

        dev = torch.device(prefer if torch.cuda.is_available() else "cpu")
        ck = MOMASK_CKPTS
        # official zip layout: ck/t2m/<transformer-dir>/opt.txt carries the
        # main opt (same shape as the authors' gen_t2m root_dir)
        model_opt = get_opt(pjoin(ck, "t2m", TRANSFORMER_DIR, "opt.txt"),
                            device=dev)
        vq_opt = get_opt(pjoin(ck, "t2m", model_opt.vq_name, "opt.txt"),
                         device=dev)
        vq_opt.dim_pose = 263
        vq_model = RVQVAE(vq_opt, vq_opt.dim_pose, vq_opt.nb_code,
                          vq_opt.code_dim, vq_opt.output_emb_width,
                          vq_opt.down_t, vq_opt.stride_t, vq_opt.width,
                          vq_opt.depth, vq_opt.dilation_growth_rate,
                          vq_opt.vq_act, vq_opt.vq_norm)
        ckpt = _load_ckpt(pjoin(ck, "t2m", vq_opt.name, "model",
                                "net_best_fid.tar"), dev)
        vq_model.load_state_dict(
            ckpt["vq_model" if "vq_model" in ckpt else "net"])

        res_opt = get_opt(
            pjoin(ck, "t2m",
                  "tres_nlayer8_ld384_ff1024_rvq6ns_cdp0.2_sw", "opt.txt"),
            device=dev)
        from models.mask_transformer.transformer import ResidualTransformer
        res_opt.num_quantizers = vq_opt.num_quantizers
        res_opt.num_tokens = vq_opt.nb_code
        res_transformer = ResidualTransformer(
            code_dim=vq_opt.code_dim, cond_mode="text",
            latent_dim=res_opt.latent_dim, ff_size=res_opt.ff_size,
            num_layers=res_opt.n_layers, num_heads=res_opt.n_heads,
            dropout=res_opt.dropout, clip_dim=512,
            shared_codebook=vq_opt.shared_codebook,
            cond_drop_prob=res_opt.cond_drop_prob,
            share_weight=res_opt.share_weight, clip_version="ViT-B/32",
            opt=res_opt)
        ckpt = _load_ckpt(pjoin(ck, "t2m", res_opt.name, "model",
                                "net_best_fid.tar"), dev)
        res_transformer.load_state_dict(ckpt["res_transformer"], strict=False)

        from models.mask_transformer.transformer import MaskTransformer
        # the authors' gen_t2m wires these from the VQ opts before building
        model_opt.num_tokens = vq_opt.nb_code
        model_opt.num_quantizers = vq_opt.num_quantizers
        model_opt.code_dim = vq_opt.code_dim
        t2m_transformer = MaskTransformer(
            code_dim=model_opt.code_dim, cond_mode="text",
            latent_dim=model_opt.latent_dim, ff_size=model_opt.ff_size,
            num_layers=model_opt.n_layers, num_heads=model_opt.n_heads,
            dropout=model_opt.dropout, clip_dim=512,
            cond_drop_prob=model_opt.cond_drop_prob,
            clip_version="ViT-B/32", opt=model_opt)
        ckpt = _load_ckpt(pjoin(ck, "t2m", TRANSFORMER_DIR, "model",
                                "latest.tar"), dev)
        t2m_transformer.load_state_dict(
            ckpt["t2m_transformer" if "t2m_transformer" in ckpt else "trans"],
            strict=False)

        length_estimator = LengthEstimator(512, 50)
        ckpt = _load_ckpt(pjoin(ck, "t2m", "length_estimator", "model",
                                "finest.tar"), dev)
        length_estimator.load_state_dict(ckpt["estimator"])

        for mdl in (vq_model, res_transformer, t2m_transformer,
                    length_estimator):
            mdl.eval()
            mdl.to(dev)

        meta = pjoin(ck, "t2m", vq_opt.name, "meta")
        self.device = dev
        self._m = {
            "torch": torch,
            "vq": vq_model,
            "res": res_transformer,
            "trans": t2m_transformer,
            "len": length_estimator,
            "mean": np.load(pjoin(meta, "mean.npy")),
            "std": np.load(pjoin(meta, "std.npy")),
        }
        return self._m

    def generate(self, text: str, seconds: float, seed: int | None = None,
                 loop: bool = False) -> np.ndarray:
        """text -> (T, 22, 3) joint positions, Y-up / +Z-forward (our layout:
        MoMask's recover_from_ric already emits x, height, forward)."""
        if self._m is None:
            raise ModelNotLoaded("call load() first")
        torch = self._m["torch"]
        if seed is None:
            seed = int(time.time() * 1000) % (2**31)
        torch.manual_seed(seed)
        np.random.seed(seed)
        seconds = float(np.clip(seconds, MIN_SECONDS, MAX_SECONDS))
        n_frames = int(round(seconds * FPS))
        n_frames = max(8, min(160, n_frames - n_frames % 4))
        token_lens = torch.LongTensor([max(2, n_frames // 4)]).to(self.device)
        m = self._m
        with torch.no_grad():
            mids = m["trans"].generate([text], token_lens,
                                       timesteps=T_STEPS, cond_scale=COND,
                                       temperature=1.0, topk_filter_thres=0.9,
                                       gsample=True)
            mids = m["res"].generate(mids, [text], token_lens,
                                     temperature=1, cond_scale=RES_COND)
            feats = m["vq"].forward_decoder(mids) \
                .detach().cpu().numpy()
        data = (feats * m["std"] + m["mean"])[0][:n_frames]
        from utils.motion_process import recover_from_ric
        joints = recover_from_ric(torch.from_numpy(data).float(), 22).numpy()
        if loop and len(joints) > 3:  # ping-pong so loop seams are smooth
            joints = np.concatenate([joints, joints[-2:0:-1]], axis=0)
        return joints

    def _torch(self):
        return self._m["torch"] if self._m else __import__("torch")

    def free_vram_mb(self) -> int | None:
        t = self._torch()
        if not t.cuda.is_available():
            return None
        free, _total = t.cuda.mem_get_info()
        return int(free / 1e6)

    def used_vram_mb(self) -> int | None:
        t = self._torch()
        if not t.cuda.is_available():
            return None
        free, total = t.cuda.mem_get_info()
        return int((total - free) / 1e6)

    def unload(self) -> None:
        torch = self._m and self._m["torch"]
        self._m = None
        if torch is not None:
            import gc
            gc.collect()
            torch.cuda.empty_cache()
