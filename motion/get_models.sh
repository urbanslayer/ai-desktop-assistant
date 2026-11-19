#!/bin/sh
# Fetch MoMask weights from the authors' official links (Google Drive,
# gdown) into the checkpoints volume. No-op when already present.
# HumanML3D T2M bundle: transformer t2m/, VQ (vq_name from t2m/opt.txt),
# residual transformer, length estimator and meta/mean+std — all in one zip.
set -eu
CK="${MOMASK_CKPTS:-/app/checkpoints}"
if [ -f "$CK/t2m/t2m_nlayer8_nhead6_ld384_ff1024_cdp0.1_rvq6ns/opt.txt" ]; then
  echo "[get_models] weights present at $CK"
  exit 0
fi
echo "[get_models] downloading HumanML3D T2M models (official link)"
mkdir -p "$CK/t2m"
python -m gdown \
  "https://drive.google.com/uc?id=1vXS7SHJBgWPt59wupQ5UUzhFObrnGkQ0" \
  -O /tmp/humanml3d_models.zip
cd "$CK/t2m"
unzip -o /tmp/humanml3d_models.zip
rm /tmp/humanml3d_models.zip
[ -f "$CK/t2m/t2m_nlayer8_nhead6_ld384_ff1024_cdp0.1_rvq6ns/opt.txt" ] || { echo "[get_models] unzip layout wrong"; ls -R "$CK" | head; exit 1; }
echo "[get_models] done"
