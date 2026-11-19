# Riko's text-to-motion service package (docs/SELF_ANIMATION.md, Tier 2).
# retarget.py and vrma.py are numpy-only on purpose so the root test suite
# imports them without torch; the MoMask wrapper (model.py) and the FastAPI
# app (app.py) pull their heavy deps lazily.
