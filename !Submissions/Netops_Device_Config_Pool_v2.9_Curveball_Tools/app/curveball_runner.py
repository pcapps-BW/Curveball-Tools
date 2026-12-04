"""Runs ONE Curveball tool's run(params) in its own process. Started by curveball.py - not meant to be run by hand.

  python -u curveball_runner.py <Curveball-Tools folder> <tool module>      (the params arrive as one JSON line on stdin)

The Curveball-Tools folder is put first on the import path and this app's own folder is taken off it, so the tool
sees only its own modules. Nothing is written into the Curveball folder (no .pyc files either). After the tool
finishes, a marker line tells the window where its report is:
  @@REPORT@@ <path>      the tool returned a report file
  @@NO_REPORT@@          it finished but returned nothing (e.g. it could not connect)
  @@AUTH_FAILED@@ <msg>  the device rejected the login
"""
import importlib
import json
import os
import sys
import traceback

REPORT_MARK = "@@REPORT@@ "
NO_REPORT_MARK = "@@NO_REPORT@@"
AUTH_MARK = "@@AUTH_FAILED@@ "


def main() -> int:
    if len(sys.argv) != 3:
        print("usage: curveball_runner.py <Curveball-Tools folder> <tool module>")
        return 2
    tools_dir, module = os.path.abspath(sys.argv[1]), sys.argv[2]
    if not module.replace("_", "").isalnum():
        print("not a valid tool name")
        return 2
    here = os.path.dirname(os.path.abspath(__file__))
    sys.dont_write_bytecode = True
    sys.path = [tools_dir] + [p for p in sys.path if p and os.path.abspath(p) != here]
    try:
        params = json.loads(sys.stdin.readline())
    except ValueError:
        print("the window did not send readable inputs")
        return 2
    sys.stdin = open(os.devnull, encoding="utf-8")      # a tool that asks for input gets end-of-file, never hangs
    try:
        mod = importlib.import_module(module)
        out = mod.run(params)
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else 1
    except Exception as e:  # noqa: BLE001 - report it, whatever it is
        if type(e).__name__ == "CredentialError":
            print(AUTH_MARK + str(e), flush=True)
            return 3
        traceback.print_exc(file=sys.stdout)
        return 1
    print(REPORT_MARK + out if isinstance(out, str) and out else NO_REPORT_MARK, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
