"""Starts the audit GUI. The audit runs in a child process that re-imports whatever script started the app;
starting from this tiny file (instead of the GUI itself) keeps that re-import instant."""
import multiprocessing
import os
import sys

if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import importlib
    importlib.import_module("netops_pool_gui").main()
