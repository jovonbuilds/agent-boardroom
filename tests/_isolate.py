"""Imported first by every test module that loads the CLI: keeps the real Antigravity install on
this machine out of the tests. With the app directory pointed at nothing, the antigravity backend
lists no sessions; with the identity variables gone, it never claims to be the caller."""
import os

for _name in [k for k in os.environ if k.startswith("ANTIGRAVITY_")]:
    del os.environ[_name]
os.environ["ANTIGRAVITY_APP_DATA_DIR"] = "/nonexistent/agent-boardroom-tests/antigravity-cli"
