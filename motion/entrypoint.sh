#!/bin/sh
set -eu
/app/motion/get_models.sh
exec uvicorn motion.app:app --host 0.0.0.0 --port 8003
