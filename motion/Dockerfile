# riko-motion — text-to-motion on eve (MoMask -> VRMA)
# Blackwell (RTX 5060 Ti, sm_120) needs torch >= 2.7 with CUDA 12.8 wheels.
FROM python:3.11-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
      git unzip curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# MoMask code (MIT) vendored at a pinned commit — not copied into the repo
ARG MOMASK_COMMIT=94a6636c9c463b7a9414c3401a6f1b67e6c51824
RUN git clone https://github.com/EricGuo5513/momask-codes.git /opt/momask \
    && git -C /opt/momask checkout "${MOMASK_COMMIT}" \
    && rm -rf /opt/momask/.git
# authors' code predates numpy 2: restore removed scalar aliases (np.float
# etc.) — pure alias renames, no behaviour change, needed to import
RUN grep -rlE "np\\.(float|int|bool|object|str)\\b" /opt/momask --include='*.py' \
    | xargs sed -i -E 's/np\.float\b/np.float64/g; s/np\.int\b/np.int64/g; s/np\.bool\b/np.bool_/g; s/np\.object\b/np.object_/g; s/np\.str\b/np.str_/g'

WORKDIR /app
COPY requirements.txt /app/motion/requirements.txt
RUN pip install --no-cache-dir torch torchvision \
      --index-url https://download.pytorch.org/whl/cu128 \
    && pip install --no-cache-dir -r /app/motion/requirements.txt

COPY __init__.py app.py model.py retarget.py vrma.py /app/motion/
COPY get_models.sh entrypoint.sh /app/motion/
RUN chmod +x /app/motion/*.sh

# weights + CLIP cache live in volumes (never in the image, never in git)
VOLUME ["/app/checkpoints", "/root/.cache/clip"]
ENV MOMASK_DIR=/opt/momask \
    MOMASK_CKPTS=/app/checkpoints \
    PYTHONUNBUFFERED=1

EXPOSE 8003
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s \
  CMD curl -fsS http://127.0.0.1:8003/health || exit 1
ENTRYPOINT ["/app/motion/entrypoint.sh"]
