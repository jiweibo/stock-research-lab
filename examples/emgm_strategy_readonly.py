"""Use only inside an already configured East Money GoldMiner paper strategy.

Set STOCKLAB_ROOT and PRIVATE_CONFIG here to absolute local paths. Neither is
a secret. Do not put your account ID in this example or commit your config.
"""
import sys

STOCKLAB_ROOT = ""  # Example: r"C:\Research\stock-research-lab"
PRIVATE_CONFIG = ""  # Example: r"C:\Users\me\private-stocklab\emgm-capture-settings.json"


def init(context):
    if not STOCKLAB_ROOT or not PRIVATE_CONFIG:
        raise ValueError("set the local checkout and private settings paths first")
    sys.path.insert(0, STOCKLAB_ROOT)
    from gm import api
    from paper_emgm_terminal import OneShot
    context.stocklab_observer = OneShot(api, PRIVATE_CONFIG)
    if context.stocklab_observer.try_capture(context) is not None:
        print("StockLab read-only export saved")


def on_account_status(context, event):
    observer = getattr(context, "stocklab_observer", None)
    if observer is not None and observer.on_status(context, event) is not None:
        print("StockLab read-only export saved")
