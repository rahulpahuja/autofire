"""Firebase project automation, in one file.

Commands (no command = setup):
    python3 firebase_automation.py configure
        Ask for your own settings (configurator URL, repo, master database, ...) and save them to .env.

    python3 firebase_automation.py setup [gmail] [--project-id ID] [--name NAME] [--region REGION] [--domain URL]
        Create and configure a Firebase project for a customer: project, Firebase, APIs, service-account
        key, Anonymous + Google sign-in, authorized domains, Realtime Database, web app config.
        Anything not passed as a flag is asked for.

    python3 firebase_automation.py consent PROJECT_ID [--shots DIR]
        Add Firebase to an existing Google Cloud project through the console, accepting the terms
        (the one-time step Google's API refuses to do for a fresh account).

    python3 firebase_automation.py interactive
        Prompted mode for an existing project, using a service-account key (auth via the API,
        which needs billing on the project).

Master database setup (required, once). Every run records its steps there.
    1. Sign in with your ADMIN account at https://console.firebase.google.com, open your OWN project. Create one if needed.
    2. Build > Realtime Database > Create Database. Copy the URL shown above the data.
    3. Gear icon > Project settings > Service accounts > Generate new private key (downloads a .json file).
    4. Move that file outside any git repo, e.g. C:\\keys\\master.json. It is a secret: never commit or share it.
    5. Run: python firebase_automation.py configure
    6. MASTER_RTDB_URL = the database URL. MASTER_KEY_PATH = full path of the .json file, without quotes.

Settings come from environment variables, then .env (see .env.example), then prompts.

As a library (uses the same settings):
    from firebase_automation import setup_account
    setup_account("customer@gmail.com", name="Customer Name")

First run creates a local .venv and installs its own dependencies. Sign-in happens once through
gcloud and once in the Chrome window the console steps open; both sessions are remembered.
"""
from __future__ import annotations

import argparse
import base64
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import uuid
import venv
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

# ----------------- DEPENDENCIES -----------------
REQUIRED_PACKAGES = {"google-auth": "google.auth", "requests": "requests", "selenium": "selenium"}
VENV_DIR = Path(__file__).parent / ".venv"
VENV_PYTHON = VENV_DIR / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def is_installed(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except ModuleNotFoundError:  # a dotted name whose parent package is absent
        return False


def ensure_dependencies():
    """Install what's missing. Outside a venv (Homebrew Python blocks pip), build .venv and re-run inside it."""
    missing = [pkg for pkg, module in REQUIRED_PACKAGES.items() if not is_installed(module)]
    if not missing:
        return
    if sys.prefix != sys.base_prefix:  # already inside a venv
        print(f"Installing missing dependencies: {', '.join(missing)}...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", *missing])
        return
    if not VENV_DIR.exists():
        print(f"Creating {VENV_DIR.name}...")
        venv.create(VENV_DIR, with_pip=True)
    python = str(VENV_PYTHON)
    if subprocess.run([python, "-m", "pip", "--version"], capture_output=True).returncode != 0:
        # with_pip=True can silently fail to bootstrap pip (seen on Windows); rebuild the venv once.
        print(f"{VENV_DIR.name} has no pip, rebuilding it...")
        shutil.rmtree(VENV_DIR)
        venv.create(VENV_DIR, with_pip=True)
        if subprocess.run([python, "-m", "pip", "--version"], capture_output=True).returncode != 0:
            subprocess.check_call([python, "-m", "ensurepip", "--upgrade"])
    print(f"Installing missing dependencies: {', '.join(missing)}...")
    subprocess.check_call([python, "-m", "pip", "install", "-q", *missing])
    if os.name == "nt":
        # Windows exec ends this process at once, so the shell would take the console back and run typed
        # answers as commands. Stay alive until the child finishes.
        sys.exit(subprocess.call([python, *sys.argv]))
    os.execv(python, [python, *sys.argv])


ensure_dependencies()

import requests
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from google.oauth2 import service_account
from selenium import webdriver
from selenium.webdriver import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys

# ----------------- MASTER CONFIGURATION -----------------
# APIs enabled on a newly created project
REQUIRED_APIS = [
    "firebase.googleapis.com",
    "identitytoolkit.googleapis.com",
    "firebasedatabase.googleapis.com",
    "iam.googleapis.com",
    "cloudresourcemanager.googleapis.com",
]

# Roles for the service account created in each new project
SERVICE_ACCOUNT_ROLES = [
    "roles/firebaseauth.admin",
    "roles/firebasedatabase.admin",
    "roles/serviceusage.serviceUsageConsumer",
]

# ----------------- SETTINGS (yours, never written into this file) -----------------
BASE_DIR = Path(__file__).parent
ENV_FILE = Path(os.environ.get("FIREBASE_AUTOMATION_ENV") or BASE_DIR / ".env")
# name: (question, suggested default, required)
SETTINGS = {
    "CONFIGURATOR_URL": ("URL of your configurator (whitelisted in every customer project)", "", True),
    "REPO_DIR": ("Local folder of your configurator git repo, for customer web configs (blank = none)", "", False),
    "CONFIG_OUTPUT_PATH": ("Web config path inside the repo ({project_id} and {customer} are replaced)",
                           "firebase-configs/{project_id}.json", True),
    "MASTER_RTDB_URL": ("ADMIN account: URL of your master Realtime Database for step reports", "", True),
    "MASTER_KEY_PATH": ("ADMIN account: path to your master service-account key JSON", "", True),
    "RTDB_LOCATION": ("Default Realtime Database region", "us-central1", True),
    "PROJECT_ID_PREFIX": ("Prefix for generated customer project ids", "customer", True),
    "SERVICE_ACCOUNT_ID": ("Name of the service account created in each project", "firebase-automation", True),
    "KEY_OUTPUT_DIR": ("Folder for customer service-account keys (keep it out of git)", str(BASE_DIR / "keys"), True),
    "CHROME_PATH": ("Google Chrome executable (blank = auto-detect)", "", False),
    "DEBUG_PORT": ("Chrome remote debugging port", "9222", True),
}


# What each setting is, shown above its question
HELP = {
    "CONFIGURATOR_URL": "The web address where YOUR configurator instance is deployed. Each customer project "
                        "allows sign-in from it.\nExample: https://my-configurator.example.com",
    "REPO_DIR": "The folder on this computer holding YOUR cloned configurator code (not the GitHub URL).\n"
                "Example: ~/code/configurator",
    "CONFIG_OUTPUT_PATH": "Where inside that folder each customer's Firebase web config is saved. "
                          "Your configurator must read it from there.",
    "MASTER_RTDB_URL": "[ADMIN account] YOUR own database that tracks customer onboarding steps (not a customer's).\n"
                       "Firebase console > your project > Realtime Database > the URL above the data.",
    "MASTER_KEY_PATH": "[ADMIN account] The private key file that lets this script write to that database.\n"
                       "Firebase console > your project > Project settings > Service accounts > Generate new private key.",
    "RTDB_LOCATION": "Where new customer databases are hosted: us-central1, europe-west1 or asia-southeast1.",
    "PROJECT_ID_PREFIX": "Start of auto-generated customer project ids, e.g. 'acme' gives acme-1a2b3c4d. "
                         "Lowercase letters, digits, hyphens; up to 21 characters.",
    "SERVICE_ACCOUNT_ID": "Name of the robot account created inside each customer project. The default is fine.",
    "KEY_OUTPUT_DIR": "Where customer private keys are saved on this computer. Not inside your repo.",
    "CHROME_PATH": "Only needed if Google Chrome is installed somewhere unusual.",
    "DEBUG_PORT": "Local port used to control Chrome. Keep the default unless it is already in use.",
}


CUSTOMER_GMAIL = ""  # set by setup_account(); names the right account in sign-in messages
PROJECT_KEY = ""  # set by create_firebase_project(); send() falls back to this project's service account

ACCOUNTS_HELP = """
Two different Google accounts are used:
  ADMIN    = YOUR account. Only for the master database (its URL and key file).
  CUSTOMER = the business owner's Gmail. It owns the new project.
             Sign in with it in EVERY browser window this script opens.
"""


TYPED = set()  # master settings entered during this run; nothing may replace them


def load_env_file():
    """Read KEY=VALUE lines from ENV_FILE. Real environment variables take precedence, except for the master
    settings: what you saved here beats a stale variable left on the machine."""
    if not ENV_FILE.exists():
        return
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip().strip("\"'")
            if key in MASTER_SETTINGS and value and key not in TYPED:
                os.environ[key] = value
            else:
                os.environ.setdefault(key, value)


def setting(name: str) -> str:
    return os.environ.get(name, "").strip() or SETTINGS[name][1]


def ask(question: str, default: str = "", required: bool = True) -> str:
    while True:
        answer = input(f"{question}{f' [{default}]' if default else ''}: ").strip() or default
        if answer or not required:
            return answer
        print("A value is required.")


MASTER_SETTINGS = ("MASTER_RTDB_URL", "MASTER_KEY_PATH")


def master_problems() -> list[str]:
    missing = [n for n in MASTER_SETTINGS if not setting(n)]
    key_path = os.path.expanduser(setting("MASTER_KEY_PATH"))
    if key_path and not os.path.isfile(key_path):
        missing.append(f"key file (nothing at {key_path})")
    return missing


def require_master():
    """Print the setup steps and ask until the master database URL and key file are usable; stop without a terminal."""
    problems = master_problems()
    if not problems:
        return
    steps = "Master database setup" + (__doc__ or "").partition("Master database setup")[2].partition("\n\n")[0]
    while problems:
        message = f"Master database not configured. Missing: {', '.join(problems)}\n\n{steps}"
        if not sys.stdin.isatty():
            raise ValueError(message)
        print(f"\n{message}\n")
        prompt_master()
        problems = master_problems()
    save_env(skip=() if confirm_save_master() else MASTER_SETTINGS)


def set_master(name: str, value: str):
    value = value.strip().strip("\"'")  # Windows "Copy as path" adds quotes
    if name == "MASTER_KEY_PATH" and value:
        value = os.path.abspath(os.path.expanduser(value))  # don't depend on the folder the next run starts in
    os.environ[name] = value
    TYPED.add(name)


def prompt_master(show_current: bool = True):
    for name in MASTER_SETTINGS:
        question, _, _ = SETTINGS[name]
        set_master(name, ask(question, setting(name) if show_current else ""))


def offer_new_master():
    """When usable master settings already exist, ask whether to keep them for this run."""
    if master_problems() or not sys.stdin.isatty():
        return  # require_master() handles these
    print("Current master database settings:")
    for name in MASTER_SETTINGS:
        print(f"  {name}={setting(name)}")
    if confirm("Use these? (n enters a new URL and key path)"):
        return
    prompt_master(show_current=False)
    if master_problems():
        require_master()  # asks again, then asks about saving
    elif confirm_save_master():
        save_env()


def confirm(question: str) -> bool:
    while True:
        answer = input(f"{question} [y/n]: ").strip().lower()
        if answer in ("y", "n"):
            return answer == "y"
        print("Type y or n.")


def confirm_save_master() -> bool:
    return confirm(f"Save MASTER_RTDB_URL and MASTER_KEY_PATH to {ENV_FILE}?")


def save_env(skip: tuple = ()):
    fd = os.open(ENV_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.writelines(f"{name}={os.environ.get(name, '')}\n" for name in SETTINGS if name not in skip)


def configure(reconfigure: bool = False):
    """Ask for every setting not answered yet (all of them with `reconfigure`) and save to ENV_FILE."""
    load_env_file()
    pending = [n for n, (_, _, required) in SETTINGS.items()
               if reconfigure or (n not in MASTER_SETTINGS  # require_master() asks for these
                                  and (n not in os.environ or (required and not os.environ[n].strip())))]
    if not pending:
        return
    if not sys.stdin.isatty():
        raise ValueError(f"Missing settings: {', '.join(pending)}. Set them in the environment or {ENV_FILE}.")
    print(f"Your settings (saved to {ENV_FILE}; '-' clears an optional value):")
    for name in pending:
        question, default, required = SETTINGS[name]
        print(f"\n{name}\n{HELP[name]}")
        answer = ask(question, os.environ.get(name) or default, required)
        if name in MASTER_SETTINGS:
            set_master(name, answer)
        else:
            os.environ[name] = "" if answer == "-" and not required else answer
    save_env(skip=MASTER_SETTINGS if reconfigure and not confirm_save_master() else ())


# Browser (console) steps
def find_chrome() -> str:
    """Google Chrome's executable: CHROME_PATH, else the standard macOS or Windows install locations."""
    candidates = [
        *([setting("CHROME_PATH")] if setting("CHROME_PATH") else []),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
    ]
    for path in candidates:
        if Path(path).exists():
            return str(path)
    raise FileNotFoundError("Google Chrome not found. Install it, or set CHROME_PATH.")
PROFILE_DIR = Path(__file__).parent / ".chrome-profile"
SHOTS_DIR = Path(__file__).parent / "selenium_shots"
CONSOLE_URL = "https://console.firebase.google.com/u/0/project/{project_id}/overview"
AUTH_BASE = "https://console.firebase.google.com/u/0/project/{project_id}/authentication"
SIGN_IN_TIMEOUT = 300
MAX_STEPS = 40
# Buttons to click while adding Firebase, in priority order
BUTTON_LABELS = ["Add Firebase", "I accept", "Accept", "Agree", "Continue", "Create project",
                 "Confirm plan", "Get started"]

EMAIL_RE = re.compile(r"^[^@\s]+@gmail\.com$", re.IGNORECASE)
# --------------------------------------------------------


class AuditReporter:
    """Handles logging step states to the master Firebase Realtime Database."""
    def __init__(self, master_db_url: str, master_key_path: str, customer_slug: str):
        self.master_db_url = master_db_url.rstrip("/")
        self.customer_slug = customer_slug
        require_master()
        print(f"Step log: {self.master_db_url}\n  using ADMIN key: {master_key_path}")

        creds = service_account.Credentials.from_service_account_file(
            master_key_path,
            scopes=["https://www.googleapis.com/auth/userinfo.email", "https://www.googleapis.com/auth/firebase.database"]
        )
        creds.refresh(Request())
        self.token = creds.token

    def log_step(self, step_name: str, step_state: str, details: dict = None):
        """
        step_state: PENDING | RUNNING | SUCCESS | FAILED
        """
        timestamp = datetime.now(timezone.utc).isoformat()
        payload = {
            "step_name": step_name,
            "step_state": step_state,
            "timestamp": timestamp,
            "details": details or {}
        }

        # Write directly to: /customer_onboarding/{customer_slug}/steps/{step_name}.json
        url = f"{self.master_db_url}/customer_onboarding/{self.customer_slug}/steps/{step_name}.json?access_token={self.token}"
        try:
            res = requests.put(url, json=payload, timeout=10)
            if not res.ok:
                print(f"[Warning] Failed to log step state to master DB: {res.text}")
        except Exception as e:
            print(f"[Warning] Failed to communicate with master DB: {e}")


def slugify(text: str) -> str:
    return re.sub(r'[^a-zA-Z0-9_-]', '_', text.strip().lower())


def extract_hostname(url_or_domain: str) -> str:
    cleaned = url_or_domain.strip()
    if not cleaned:
        return ""
    if not cleaned.startswith(("http://", "https://")):
        cleaned = f"https://{cleaned}"
    try:
        return urlparse(cleaned).hostname or ""
    except Exception:
        return url_or_domain.strip()


DOMAIN_RE = re.compile(r"^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]$")


def sign_in_domain(value: str, source: str) -> str:
    """The hostname to authorize for sign-in, or "" for a blank value. Rejects what can't be a deployed website."""
    host = extract_hostname(value)
    if not host or host == "localhost":  # Firebase authorizes localhost in every project
        return host
    if not DOMAIN_RE.match(host) or host in ("github.com", "www.github.com"):
        raise ValueError(f"{source} is '{value}', which is not a website address customers can sign in from. "
                         "Use the deployed site, e.g. https://my-configurator.example.com")
    return host


# ----------------- GOOGLE APIs -----------------
class ToSNotAcceptedError(Exception):
    """A fresh Google account/project needs the Cloud terms of service accepted once through
    a browser; the API refuses to do it. We handle this by driving the console (see add_firebase)."""


class GoogleApiError(Exception):
    """Google answered a request with an error."""


class ProjectAccessDeniedError(Exception):
    """Google still refuses to let the signed-in account use the project as its quota project."""


def quota_project_denied(res: requests.Response) -> bool:
    # 403 while access propagates, 400 while the new project itself is not visible yet
    return res.status_code in (400, 403) and "USER_PROJECT_DENIED" in res.text


def check(res: requests.Response) -> requests.Response:
    if not res.ok:
        if quota_project_denied(res):
            raise ProjectAccessDeniedError(
                f"Google still refuses access to the project (HTTP {res.status_code}). New access can take several "
                "minutes. Run again later and enter the SAME project ID to resume; a blank ID creates another "
                f"project and starts the wait over.\n{res.text}")
        if res.status_code == 400 and "UREQ_TOS_NOT_ACCEPTED" in res.text:
            raise ToSNotAcceptedError(res.text)
        raise GoogleApiError(f"HTTP {res.status_code}: {res.text}")
    return res


def send(method, url: str, attempts: int = 41, **kwargs) -> requests.Response:
    """`method` is requests.get/post/patch. A user token needs access to the quota project, which Google can take
    several minutes to apply to a new project. While it is refused, try the project's own service account, which
    needs no quota project, and otherwise wait (10 minutes by default)."""
    for attempt in range(1, attempts + 1):
        res = method(url, timeout=30, **kwargs)
        if not quota_project_denied(res):
            return res
        own_headers = project_key_headers()
        if own_headers:
            own_res = method(url, timeout=30, **{**kwargs, "headers": own_headers})
            if own_res.status_code not in (401, 403):  # it lacks some roles, and its own can lag too
                return own_res
        if attempt < attempts:
            print(f"Google is still applying access to the new project, checking again in 15s "
                  f"({attempt}/{attempts - 1})...")
            time.sleep(15)
    return res


def project_key_headers() -> dict | None:
    """Headers for the new project's service account, or None while it has no usable key."""
    if not PROJECT_KEY:
        return None
    try:
        return {"Authorization": f"Bearer {service_account_token(PROJECT_KEY)}", "Content-Type": "application/json"}
    except GoogleAuthError:  # a new key can be rejected for a short while
        return None


def wait_operation(api_base: str, name: str, headers: dict, timeout: int = 300):
    deadline = time.time() + timeout
    while time.time() < deadline:
        res = send(requests.get, f"{api_base}/{name}", headers=headers)
        res.raise_for_status()
        op = res.json()
        if op.get("done"):
            if "error" in op:
                raise Exception(op["error"])
            return op
        time.sleep(3)
    raise TimeoutError(f"Operation {name} timed out")


def start_operation(url: str, api_base: str, headers: dict, body: dict, **send_options):
    """POST a long-running request and wait for it. A 409 means it already exists."""
    res = send(requests.post, url, headers=headers, json=body, **send_options)
    if res.status_code == 409:
        return
    check(res)
    wait_operation(api_base, res.json()["name"], headers)


def ensure(what: str, is_done, do, checks: int = 10):
    """Skip `do` when `is_done()` says Google already has `what`; otherwise do it and check that it took effect."""
    error = None

    def verified() -> bool:
        nonlocal error
        try:
            return bool(is_done())
        except GoogleApiError as e:  # a new project can refuse reads for a while; `do` reports lasting problems
            error = e
            return False

    if verified():
        print(f"  ✔ {what}: already done, skipped")
        return
    print(f"  … {what}")
    do()
    for attempt in range(1, checks + 1):
        if verified():
            print(f"  ✔ {what}: done and checked")
            return
        if attempt < checks:
            time.sleep(3)  # Google's reads can lag behind its writes
    raise RuntimeError(f"{what}: the step ran, but Google does not show it as done. Run again with the same "
                       f"project ID to retry it.{f' Last error: {error}' if error else ''}")


def project_exists(project_id: str, headers: dict) -> bool:
    res = requests.get(f"https://cloudresourcemanager.googleapis.com/v3/projects/{project_id}",
                       headers=headers, timeout=30)
    if res.status_code in (403, 404):  # 403 also means "no such project"
        return False
    if check(res).json().get("state") == "DELETE_REQUESTED":
        raise RuntimeError(f"Project {project_id} is scheduled for deletion. Restore it or use another project.")
    return True


def create_project(project_id: str, display_name: str, headers: dict):
    crm = "https://cloudresourcemanager.googleapis.com/v3"
    res = send(requests.post, f"{crm}/projects", headers=headers,
               json={"projectId": project_id, "displayName": display_name[:30]})
    if res.status_code == 409:
        raise RuntimeError(f"The project ID {project_id} is taken, and this Gmail cannot open that project. "
                           "Sign in with the Gmail that created it, or leave the project ID blank.")
    wait_operation(crm, check(res).json()["name"], headers)


def apis_enabled(project_id: str, headers: dict) -> bool:
    names = [f"projects/{project_id}/services/{api}" for api in REQUIRED_APIS]
    res = check(requests.get(f"https://serviceusage.googleapis.com/v1/projects/{project_id}/services:batchGet",
                             headers=headers, params={"names": names}, timeout=30))
    enabled = [s for s in res.json().get("services", []) if s.get("state") == "ENABLED"]
    return len(enabled) == len(REQUIRED_APIS)


def resource_exists(url: str, headers: dict, **send_options) -> bool:
    res = send(requests.get, url, headers=headers, **send_options)
    return res.status_code != 404 and check(res).ok


def firebase_added(project_id: str, headers: dict) -> bool:
    res = send(requests.get, f"https://firebase.googleapis.com/v1beta1/projects/{project_id}", headers=headers,
               attempts=1)
    return res.ok  # not readable yet counts as not added: adding it again is harmless


def roles_granted(project_id: str, email: str, headers: dict) -> bool:
    url = f"https://cloudresourcemanager.googleapis.com/v1/projects/{project_id}:getIamPolicy"
    bindings = check(send(requests.post, url, headers=headers, json={})).json().get("bindings", [])
    held = {b["role"] for b in bindings if f"serviceAccount:{email}" in b.get("members", []) and "condition" not in b}
    return held.issuperset(SERVICE_ACCOUNT_ROLES)


def grant_roles(project_id: str, email: str, headers: dict):
    crm = f"https://cloudresourcemanager.googleapis.com/v1/projects/{project_id}"
    member = f"serviceAccount:{email}"
    for _ in range(5):  # a new service account can take a few seconds to propagate
        policy = check(send(requests.post, f"{crm}:getIamPolicy", headers=headers, json={})).json()
        bindings = policy.setdefault("bindings", [])
        for role in SERVICE_ACCOUNT_ROLES:
            binding = next((b for b in bindings if b["role"] == role), None)
            if binding is None:
                bindings.append({"role": role, "members": [member]})
            elif member not in binding["members"]:
                binding["members"].append(member)
        res = send(requests.post, f"{crm}:setIamPolicy", headers=headers, json={"policy": policy})
        if res.ok:
            return
        time.sleep(3)
    check(res)


def key_is_active(key_path: str, headers: dict) -> bool:
    """Whether Google still accepts the saved key (it may have been deleted or disabled in the console)."""
    try:
        key = json.loads(Path(key_path).read_text(encoding="utf-8"))
        account = f"projects/{key['project_id']}/serviceAccounts/{key['client_email']}"
        url = f"https://iam.googleapis.com/v1/{account}/keys/{key['private_key_id']}"
    except (ValueError, KeyError, TypeError):  # incomplete or damaged file
        return False
    res = send(requests.get, url, headers=headers)
    return res.status_code != 404 and not check(res).json().get("disabled", False)


def download_service_account_key(project_id: str, email: str, headers: dict, key_path: str) -> str:
    """Return the path of a working key for the project's service account, creating one only if none is saved."""
    # Used when Windows refuses the chosen folder (OneDrive sync, Controlled Folder Access).
    fallback = Path.home() / ".firebase-automation" / "keys" / Path(key_path).name
    for existing in (key_path, str(fallback)):
        if os.path.exists(existing):  # don't mint a new key on every re-run
            if key_is_active(existing, headers):
                print("  ✔ Service account key: already saved and active, skipped")
                return existing
            unusable = f"{existing}.unusable-{int(time.time())}"
            os.replace(existing, unusable)
            print(f"  Google no longer accepts the saved key. Kept as {unusable}; creating a new one.")
    print("  … Service account key")
    url = f"https://iam.googleapis.com/v1/projects/{project_id}/serviceAccounts/{email}/keys"
    for delay in (2, 4, 8, 16, 32, 60):  # IAM is eventually consistent: a new account can 404 for a while
        res = send(requests.post, url, headers=headers, json={})
        if res.status_code != 404:
            break
        print(f"Service account not visible yet, retrying in {delay}s...")
        time.sleep(delay)
    else:
        res = send(requests.post, url, headers=headers, json={})
    check(res)
    key = base64.b64decode(res.json()["privateKeyData"])
    try:
        write_private_file(key_path, key)
    except PermissionError as err:
        fallback.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_private_file(str(fallback), key)
        print(f"Windows refused to write {key_path} ({err.strerror}).\nKey saved here instead: {fallback}")
        key_path = str(fallback)
    if Path(key_path).read_bytes() != key:
        raise RuntimeError(f"The key file {key_path} was not saved correctly.")
    print("  ✔ Service account key: done and checked")
    return key_path


def write_private_file(path: str, data: bytes):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def create_firebase_project(project_id: str, display_name: str, headers: dict, key_path: str) -> str:
    fb = "https://firebase.googleapis.com/v1beta1"
    su = "https://serviceusage.googleapis.com/v1"
    # Creating the project, enabling its first APIs and creating its key don't name it as the quota project:
    # access to it may not be in effect yet. Only the Firebase APIs need that from a user token.
    creation_headers = {k: v for k, v in headers.items() if k != "x-goog-user-project"}
    ensure("Google Cloud project", lambda: project_exists(project_id, creation_headers),
           lambda: create_project(project_id, display_name, creation_headers), checks=40)
    ensure("Google APIs", lambda: apis_enabled(project_id, creation_headers),
           lambda: start_operation(f"{su}/projects/{project_id}/services:batchEnable", su, creation_headers,
                                   {"serviceIds": REQUIRED_APIS}))

    accounts = f"https://iam.googleapis.com/v1/projects/{project_id}/serviceAccounts"
    account_id = setting("SERVICE_ACCOUNT_ID")
    email = f"{account_id}@{project_id}.iam.gserviceaccount.com"
    ensure("Service account", lambda: resource_exists(f"{accounts}/{email}", creation_headers),
           lambda: check(send(requests.post, accounts, headers=creation_headers, json={
               "accountId": account_id, "serviceAccount": {"displayName": "Firebase Automation"}})), checks=40)
    ensure("Service account roles", lambda: roles_granted(project_id, email, creation_headers),
           lambda: grant_roles(project_id, email, creation_headers))
    global PROJECT_KEY
    PROJECT_KEY = key_path = download_service_account_key(project_id, email, creation_headers, key_path)

    ensure("Firebase on the project", lambda: firebase_added(project_id, headers),
           lambda: add_firebase_via_api(project_id, fb, headers), checks=40)
    return key_path


def add_firebase_via_api(project_id: str, fb: str, headers: dict):
    """Add Firebase through the API, or in the browser while the API still refuses this account."""
    url = f"{fb}/projects/{project_id}:addFirebase"
    try:
        start_operation(url, fb, headers, {}, attempts=9)
    except ProjectAccessDeniedError:
        print("Google's API is still refusing access; adding Firebase in a browser window instead...")
        add_firebase(project_id, SHOTS_DIR)
        if not firebase_added(project_id, headers):  # the browser run did not finish adding it
            start_operation(url, fb, headers, {})


def service_account_token(key_path: str) -> str:
    creds = service_account.Credentials.from_service_account_file(
        key_path,
        scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
    creds.refresh(Request())
    return creds.token


def service_account_project(key_path: str) -> str:
    return json.loads(Path(key_path).read_text(encoding="utf-8")).get("project_id", "")


def gcloud_access_token(email: str) -> str:
    gcloud = shutil.which("gcloud")  # resolves gcloud.cmd on Windows
    if gcloud is None:
        raise FileNotFoundError("gcloud not found. Install the Google Cloud CLI and reopen the terminal.")
    cmd = [gcloud, "auth", "print-access-token", f"--account={email}"]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"Opening the browser: sign in as the CUSTOMER account {email}, not your ADMIN account.")
        subprocess.run([gcloud, "auth", "login", email], check=True)
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return result.stdout.strip()


# ----------------- FIREBASE CONSOLE (SELENIUM) -----------------
def start_browser() -> tuple[webdriver.Chrome, subprocess.Popen]:
    """Launch a normal Chrome (Google rejects sign-in in Selenium-launched browsers), then attach."""
    port = int(setting("DEBUG_PORT"))
    chrome = subprocess.Popen([
        find_chrome(), f"--remote-debugging-port={port}", f"--user-data-dir={PROFILE_DIR}",
        "--no-first-run", "--start-fullscreen",
    ])
    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            break
        except OSError:
            time.sleep(0.5)
    else:
        chrome.terminate()
        raise RuntimeError(f"Chrome did not open port {port}. Close every Chrome window this script opened earlier "
                           "(they keep its profile busy), then run again with the same project ID.")
    options = webdriver.ChromeOptions()
    options.debugger_address = f"127.0.0.1:{port}"
    driver = webdriver.Chrome(options=options)
    driver.fullscreen_window()  # covers a window that was already open and ignored --start-fullscreen
    return driver, chrome


def wait_for_sign_in(driver: webdriver.Chrome, url: str):
    driver.get(url)
    if "accounts.google.com" not in driver.current_url:
        return
    print(f"In the Chrome window sign in as the CUSTOMER account {CUSTOMER_GMAIL or '(the project owner)'}, "
          f"not your ADMIN account (waiting up to {SIGN_IN_TIMEOUT}s)...")
    deadline = time.time() + SIGN_IN_TIMEOUT
    while "accounts.google.com" in driver.current_url:
        if time.time() > deadline:
            raise TimeoutError("Sign-in was not completed in time")
        time.sleep(2)


def tick_checkboxes(driver: webdriver.Chrome) -> int:
    ticked = 0
    boxes = driver.find_elements(By.CSS_SELECTOR, "input[type=checkbox], [role=checkbox]")
    for box in boxes:
        checked = box.get_attribute("checked") or box.get_attribute("aria-checked") == "true"
        if not checked:
            driver.execute_script("arguments[0].click()", box)
            ticked += 1
    return ticked


def click_next_button(driver: webdriver.Chrome):
    for label in BUTTON_LABELS:
        xpath = (f"//button[normalize-space()='{label}' or .//*[normalize-space()='{label}']]"
                 f"[not(@disabled)][not(@aria-disabled='true')]")
        for el in driver.find_elements(By.XPATH, xpath):
            if el.is_displayed():
                driver.execute_script("arguments[0].click()", el)
                return label
    return None


def add_firebase(project_id: str, shots: Path):
    shots.mkdir(parents=True, exist_ok=True)
    driver, chrome = start_browser()
    try:
        wait_for_sign_in(driver, CONSOLE_URL.format(project_id=project_id))
        idle = 0
        for step in range(1, MAX_STEPS + 1):
            time.sleep(3)
            driver.save_screenshot(str(shots / f"step_{step:02d}.png"))
            ticked = tick_checkboxes(driver)
            clicked = click_next_button(driver)
            print(f"[{step}] url={driver.current_url[:90]} ticked={ticked} clicked={clicked}")
            idle = 0 if (ticked or clicked) else idle + 1
            if idle >= 3:
                break
        print(f"Finished at: {driver.current_url}")
    finally:
        driver.quit()
        chrome.terminate()


def mouse_click(driver: webdriver.Chrome, element, label: str):
    """Real mouse click on `element`, logging its position and saving a screenshot first for debugging."""
    driver.execute_script("arguments[0].scrollIntoView({block: 'center'})", element)
    rect = driver.execute_script("return arguments[0].getBoundingClientRect().toJSON()", element)
    print(f"[click] {label}: rect={rect} viewport={driver.execute_script('return [innerWidth, innerHeight]')}")
    SHOTS_DIR.mkdir(exist_ok=True)
    driver.save_screenshot(str(SHOTS_DIR / f"click_{label.replace(' ', '_')}.png"))
    ActionChains(driver).move_to_element(element).click().perform()


def click_text(driver: webdriver.Chrome, text: str, timeout: int = 15, allow_hidden: bool = False):
    xpath = f"//*[normalize-space(text())='{text}']"
    deadline = time.time() + timeout
    while time.time() < deadline:
        for el in driver.find_elements(By.XPATH, xpath):
            if el.is_displayed():
                driver.execute_script("arguments[0].click()", el)
                return
        time.sleep(0.5)
    if allow_hidden:  # e.g. a Save button below the fold of a tall dialog counts as not displayed
        matches = driver.find_elements(By.XPATH, xpath)
        if matches:
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'}); arguments[0].click()", matches[-1])
            return
    raise LookupError(f"'{text}' not found on {driver.current_url}")


def turn_on_switches(driver: webdriver.Chrome):
    for switch in driver.find_elements(By.CSS_SELECTOR, "[role=switch]"):
        if switch.is_displayed() and switch.get_attribute("aria-checked") == "false":
            driver.execute_script("arguments[0].click()", switch)


def pick_support_email(driver: webdriver.Chrome):
    """Choose the account's email in the Google provider's 'Support email for project' dropdown."""
    box = driver.find_element(By.CSS_SELECTOR, "fire-support-email-selector mat-select")
    if "@" in box.text:  # already configured by an earlier run
        return
    mouse_click(driver, box, "support_email_dropdown")  # Material selects ignore scripted clicks
    time.sleep(1.5)
    options = [o for o in driver.find_elements(By.CSS_SELECTOR, "mat-option") if o.is_displayed()]
    if not options:
        raise LookupError("No support email options in the dropdown")
    driver.execute_script("arguments[0].click()", options[0])


def page_text(driver: webdriver.Chrome) -> str:
    return driver.find_element(By.TAG_NAME, "body").text


def try_add_domain(driver: webdriver.Chrome, candidate: str) -> bool:
    """Type `candidate` into the Add domain dialog and submit. True if the dialog accepted it."""
    click_text(driver, "Add domain")
    time.sleep(1)
    field = next(e for e in driver.find_elements(By.CSS_SELECTOR, "input[type=text]") if e.is_displayed())
    field.send_keys(candidate, Keys.TAB)  # tab out so the form validates
    time.sleep(1)
    button = driver.find_element(By.XPATH, "//button[normalize-space()='Add' or .//*[normalize-space(text())='Add']]")
    if button.get_attribute("disabled") is None:
        mouse_click(driver, button, f"add_domain_{candidate}")
    time.sleep(3)
    if any(e.is_displayed() for e in driver.find_elements(By.CSS_SELECTOR, "input[type=text]")):
        click_text(driver, "Cancel", timeout=3, allow_hidden=True)  # rejected: dialog is still open
        time.sleep(1)
        return False
    return True


def add_domains_via_api(project_id: str, domains: list[str], headers: dict) -> list[str]:
    """Whitelist `domains` with the Auth admin API and return the list Google has saved. Works without billing
    once the console has turned Auth on."""
    url = f"https://identitytoolkit.googleapis.com/admin/v2/projects/{project_id}/config"

    def saved_domains() -> list[str]:
        return check(send(requests.get, url, attempts=5, headers=headers)).json().get("authorizedDomains", [])

    saved = saved_domains()
    missing = [d for d in domains if d not in saved]
    if not missing:
        print("  ✔ Authorized domains: already done, skipped")
    else:
        check(send(requests.patch, f"{url}?updateMask=authorizedDomains", attempts=5, headers=headers,
                   json={"authorizedDomains": saved + missing}))
        for _ in range(5):  # read it back: an accepted write is not proof that it was saved
            saved = saved_domains()
            missing = [d for d in domains if d not in saved]
            if not missing:
                break
            time.sleep(3)
        else:
            raise RuntimeError(f"not in the saved domain list: {', '.join(missing)}")
        print("  ✔ Authorized domains: done and checked")
    return saved


def open_authorized_domains(driver: webdriver.Chrome):
    try:
        click_text(driver, "Authorized domains")
    except LookupError:
        click_text(driver, "Authorised domains", timeout=3)  # British and Indian English consoles


def add_domains(driver: webdriver.Chrome, base: str, domains: list[str]):
    """Whitelist each domain. Firebase normally wants a bare hostname, so try the URL forms first, then fall back."""
    for domain in domains:
        driver.get(f"{base}/settings")
        time.sleep(5)
        open_authorized_domains(driver)
        time.sleep(2)
        if domain in page_text(driver):
            continue
        for candidate in (f"https://{domain}", domain, f"{domain}/"):
            if try_add_domain(driver, candidate):
                print(f"Authorized domain accepted as: {candidate}")
                break
        else:
            raise RuntimeError(f"Firebase rejected every form of '{domain}'")
        driver.save_screenshot(str(SHOTS_DIR / f"auth_domain_{domain}.png"))
        driver.refresh()
        time.sleep(5)
        open_authorized_domains(driver)
        time.sleep(2)
        if domain not in page_text(driver):
            raise RuntimeError(f"'{domain}' is not in the saved domain list")


def disabled_providers(project_id: str, headers: dict) -> list[str]:
    """Which of Anonymous and Google sign-in are not on yet, according to Google."""
    base = f"https://identitytoolkit.googleapis.com/admin/v2/projects/{project_id}"
    disabled = []
    for name, path in (("Anonymous", "config"), ("Google", "defaultSupportedIdpConfigs/google.com")):
        res = send(requests.get, f"{base}/{path}", headers=headers)
        found = {} if res.status_code == 404 else check(res).json()  # 404: never configured
        state = found.get("signIn", {}).get("anonymous", {}) if name == "Anonymous" else found
        if not state.get("enabled"):
            disabled.append(name)
    return disabled


def enable_providers_in_console(project_id: str, providers: list[str]):
    SHOTS_DIR.mkdir(exist_ok=True)
    driver, chrome = start_browser()
    try:
        wait_for_sign_in(driver, f"{AUTH_BASE.format(project_id=project_id)}/providers")
        time.sleep(6)
        try:
            click_text(driver, "Get started", timeout=3)  # only on a project without Auth yet
            time.sleep(6)
        except LookupError:
            pass
        for provider in providers:
            try:
                click_text(driver, provider, timeout=3)
            except LookupError:  # once a provider is enabled, the rest sit behind this button
                click_text(driver, "Add new provider")
                time.sleep(2)
                click_text(driver, provider)
            time.sleep(2)
            turn_on_switches(driver)
            time.sleep(2)  # the Google form reveals its extra fields after Enable is on
            if provider == "Google":
                pick_support_email(driver)
            driver.save_screenshot(str(SHOTS_DIR / f"auth_{provider.lower()}_form.png"))
            click_text(driver, "Save", timeout=5, allow_hidden=True)
            time.sleep(3)
            driver.save_screenshot(str(SHOTS_DIR / f"auth_{provider.lower()}_saved.png"))
    finally:
        driver.quit()
        chrome.terminate()


def add_domains_in_console(project_id: str, domains: list[str]):
    SHOTS_DIR.mkdir(exist_ok=True)
    base = AUTH_BASE.format(project_id=project_id)
    driver, chrome = start_browser()
    try:
        wait_for_sign_in(driver, f"{base}/settings")
        add_domains(driver, base, domains)
    finally:
        driver.quit()
        chrome.terminate()


def enable_auth(project_id: str, domains: list[str], headers: dict) -> list[str]:
    """Turn on Anonymous and Google sign-in via the console (no billing needed) and whitelist domains.
    Opens the browser only for what is missing. Returns the authorized domains."""
    ensure("Anonymous and Google sign-in", lambda: not disabled_providers(project_id, headers),
           lambda: enable_providers_in_console(project_id, disabled_providers(project_id, headers)))
    try:
        return add_domains_via_api(project_id, domains, headers)
    except Exception as e:
        print(f"Could not add the domains through the API ({e}); using the console page instead...")
        add_domains_in_console(project_id, domains)
        return domains


# ----------------- WEB APP CONFIG -----------------
def web_config_path(project_id: str, customer_slug: str) -> Path:
    repo = setting("REPO_DIR")
    if not repo:
        return Path(setting("KEY_OUTPUT_DIR")).expanduser() / f"{project_id}-web-config.json"
    root = Path(repo).expanduser()
    if not root.is_dir():
        raise FileNotFoundError(f"REPO_DIR '{root}' is not a folder. Clone your repo first, or run 'configure'.")
    relative = setting("CONFIG_OUTPUT_PATH").replace("{project_id}", project_id).replace("{customer}", customer_slug)
    return root / relative


def write_web_config(project_id: str, database_url: str, headers: dict, path: Path):
    """Register a web app (once) and save the client config the configurator needs to reach this project."""
    fb = "https://firebase.googleapis.com/v1beta1"
    apps_url = f"{fb}/projects/{project_id}/webApps"
    apps = check(send(requests.get, apps_url, headers=headers)).json().get("apps", [])
    if apps:
        app_id = apps[0]["appId"]
    else:
        res = check(send(requests.post, apps_url, headers=headers, json={"displayName": "Configurator"}))
        app_id = wait_operation(fb, res.json()["name"], headers)["response"]["appId"]
    config = check(send(requests.get, f"{apps_url}/{app_id}/config", headers=headers)).json()
    config["databaseURL"] = database_url
    text = json.dumps(config, indent=2) + "\n"
    if path.exists() and path.read_text(encoding="utf-8") == text:
        print("  ✔ Web app config: already done, skipped")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if path.read_text(encoding="utf-8") != text:
        raise RuntimeError(f"The web config {path} was not saved correctly.")
    print("  ✔ Web app config: done and checked")


def find_database_url(project_id: str, headers: dict) -> str:
    """URL of the existing default database, or "" if there is none. It differs by region, so ask instead of guessing."""
    url = f"https://firebasedatabase.googleapis.com/v1beta/projects/{project_id}/locations/-/instances"
    instances = check(send(requests.get, url, headers=headers)).json().get("instances", [])
    for instance in instances:
        if instance.get("type") == "DEFAULT_DATABASE":
            return instance["databaseUrl"]
    return ""


def create_database(project_id: str, location: str, headers: dict):
    url = (f"https://firebasedatabase.googleapis.com/v1beta/projects/{project_id}/locations/{location}/instances"
           f"?databaseId={project_id}-default-rtdb")
    res = send(requests.post, url, headers=headers, json={"type": "DEFAULT_DATABASE"})
    if res.status_code != 409 and "Only one default database" not in res.text:
        check(res)


# ----------------- PROVISIONING -----------------
def provision(customer_name: str, target_project_id: str, target_key_path: str, extra_domain_input: str,
              db_location: str, create_project: bool, access_token: str = None,
              auth_via_console: bool = False):
    customer_slug = slugify(customer_name)
    reporter = AuditReporter(setting("MASTER_RTDB_URL"), os.path.expanduser(setting("MASTER_KEY_PATH")),
                             customer_slug)

    default_host = sign_in_domain(setting("CONFIGURATOR_URL"), "CONFIGURATOR_URL")
    if not default_host:
        raise ValueError("CONFIGURATOR_URL is not a valid URL. Run 'configure'.")
    config_path = web_config_path(target_project_id, customer_slug)  # fail before creating anything
    key_dir = Path(setting("KEY_OUTPUT_DIR")).expanduser().resolve()
    repo = setting("REPO_DIR")
    if repo and key_dir.is_relative_to(Path(repo).expanduser().resolve()):
        raise ValueError("KEY_OUTPUT_DIR is inside REPO_DIR; private keys could get committed.")
    extra_host = sign_in_domain(extra_domain_input, "The customer's website")
    print(f"Domains to authorize for sign-in: {default_host} (your CONFIGURATOR_URL), "
          f"{extra_host or 'none'} (customer's website)")
    if default_host == "localhost":
        print("[Warning] CONFIGURATOR_URL is localhost, so no deployed site is added. Run 'configure' to change it.")

    # ----------------------------------------------------
    # STEP 1: AUTHENTICATE WITH TARGET PROJECT
    # ----------------------------------------------------
    step = "01_authenticate_target"
    reporter.log_step(step, "RUNNING", {"project_id": target_project_id})
    print(f"\n[1/5] Authenticating with target project '{target_project_id}'...")

    try:
        target_token = access_token or service_account_token(target_key_path)
        target_headers = {
            "Authorization": f"Bearer {target_token}",
            "Content-Type": "application/json",
            "x-goog-user-project": target_project_id
        }
        if target_key_path and service_account_project(target_key_path) == target_project_id:
            del target_headers["x-goog-user-project"]  # its own project is already the quota project
        reporter.log_step(step, "SUCCESS")
        print("✔ Target project authenticated.")
    except Exception as e:
        reporter.log_step(step, "FAILED", {"error": str(e)})
        raise

    key_out = None
    if create_project:
        step = "01b_create_project"
        reporter.log_step(step, "RUNNING", {"project_id": target_project_id})
        print(f"Creating project '{target_project_id}' and enabling Firebase & APIs...")
        try:
            key_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            key_out = str(key_dir / f"{target_project_id}-service-account.json")
            try:
                key_out = create_firebase_project(target_project_id, customer_name, target_headers, key_out)
            except ToSNotAcceptedError:
                print("Cloud terms of service not yet accepted for this account; "
                      "accepting them in a browser window (one-time)...")
                add_firebase(target_project_id, SHOTS_DIR)
                key_out = create_firebase_project(target_project_id, customer_name, target_headers, key_out)
            reporter.log_step(step, "SUCCESS", {"key_file": key_out})
            print(f"✔ Project ready. Service account key saved to: {key_out}")
        except Exception as e:
            reporter.log_step(step, "FAILED", {"error": str(e)})
            raise

    authorized_domains = [h for h in (default_host, extra_host) if h]  # replaced by the real list in step 2
    if not auth_via_console:  # the Identity Platform API needs billing; the console doesn't
        # ----------------------------------------------------
        # STEP 2: CONFIGURE AUTH DOMAINS & ANONYMOUS SIGN-IN
        # ----------------------------------------------------
        step = "02_auth_config_and_domains"
        reporter.log_step(step, "RUNNING")
        print("[2/5] Configuring Anonymous Auth & Authorized Domains...")

        try:
            get_config_url = f"https://identitytoolkit.googleapis.com/admin/v2/projects/{target_project_id}/config"
            get_res = send(requests.get, get_config_url, headers=target_headers)
            if get_res.status_code == 404:  # Identity Platform isn't initialized on a fresh project
                init_url = f"https://identitytoolkit.googleapis.com/v2/projects/{target_project_id}/identityPlatform:initializeAuth"
                check(send(requests.post, init_url, headers=target_headers, json={}))
                get_res = send(requests.get, get_config_url, headers=target_headers)

            check(get_res)
            existing_domains = get_res.json().get("authorizedDomains", [])
            authorized_domains = existing_domains or ["localhost", "127.0.0.1"]

            for host in [default_host, extra_host]:
                if host and host not in authorized_domains:
                    authorized_domains = authorized_domains + [host]

            patch_url = f"https://identitytoolkit.googleapis.com/admin/v2/projects/{target_project_id}/config?updateMask=signIn.anonymous.enabled,authorizedDomains"
            patch_body = {
                "signIn": {"anonymous": {"enabled": True}},
                "authorizedDomains": authorized_domains
            }

            def auth_config_done() -> bool:
                config = check(send(requests.get, get_config_url, headers=target_headers)).json()
                return (config.get("signIn", {}).get("anonymous", {}).get("enabled", False)
                        and set(authorized_domains) <= set(config.get("authorizedDomains", [])))

            ensure("Anonymous sign-in and domains", auth_config_done,
                   lambda: check(send(requests.patch, patch_url, headers=target_headers, json=patch_body)))

            reporter.log_step(step, "SUCCESS", {"authorized_domains": authorized_domains})
            print(f"✔ Anonymous sign-in enabled & domains whitelisted: {', '.join(authorized_domains)}")
        except Exception as e:
            reporter.log_step(step, "FAILED", {"error": str(e)})
            raise

        # ----------------------------------------------------
        # STEP 3: CONFIGURE GOOGLE SIGN-IN PROVIDER
        # ----------------------------------------------------
        step = "03_enable_google_provider"
        reporter.log_step(step, "RUNNING")
        print("[3/5] Enabling Google Identity Provider...")

        try:
            idp_url = f"https://identitytoolkit.googleapis.com/admin/v2/projects/{target_project_id}/defaultSupportedIdpConfigs/google.com"

            def enable_google():
                payload = {"name": f"projects/{target_project_id}/defaultSupportedIdpConfigs/google.com", "enabled": True}
                if resource_exists(idp_url, target_headers):
                    res = send(requests.patch, f"{idp_url}?updateMask=enabled", headers=target_headers, json=payload)
                else:
                    create_url = f"https://identitytoolkit.googleapis.com/admin/v2/projects/{target_project_id}/defaultSupportedIdpConfigs?idpId=google.com"
                    res = send(requests.post, create_url, headers=target_headers, json=payload)
                check(res)

            ensure("Google sign-in", lambda: "Google" not in disabled_providers(target_project_id, target_headers),
                   enable_google)

            reporter.log_step(step, "SUCCESS")
            print("✔ Google Sign-in enabled.")
        except Exception as e:
            reporter.log_step(step, "FAILED", {"error": str(e)})
            raise

    if auth_via_console:
        step = "02_auth_via_console"
        reporter.log_step(step, "RUNNING")
        print("[2-3/5] Enabling Anonymous & Google sign-in and domains via the Firebase console...")
        try:
            authorized_domains = enable_auth(target_project_id, authorized_domains, target_headers)
            reporter.log_step(step, "SUCCESS", {"authorized_domains": authorized_domains})
            print(f"✔ Auth configured. Authorized domains on {target_project_id}: {', '.join(authorized_domains)}")
        except Exception as e:
            reporter.log_step(step, "FAILED", {"error": str(e)})
            raise

    # ----------------------------------------------------
    # STEP 4: PROVISION REALTIME DATABASE
    # ----------------------------------------------------
    step = "04_create_realtime_database"
    reporter.log_step(step, "RUNNING", {"location": db_location})
    print(f"[4/5] Creating Realtime Database instance in {db_location}...")

    try:
        ensure("Realtime Database", lambda: find_database_url(target_project_id, target_headers),
               lambda: create_database(target_project_id, db_location, target_headers))
        db_url = find_database_url(target_project_id, target_headers)
        print(f"✔ Realtime Database: {db_url}")
        reporter.log_step(step, "SUCCESS", {"database_url": db_url})
    except Exception as e:
        reporter.log_step(step, "FAILED", {"error": str(e)})
        raise

    step = "05_write_web_config"
    reporter.log_step(step, "RUNNING")
    print("[5/5] Writing the web app config...")
    try:
        write_web_config(target_project_id, db_url, target_headers, config_path)
        reporter.log_step(step, "SUCCESS", {"config_file": str(config_path)})
        print(f"✔ Web config saved to: {config_path}")
    except Exception as e:
        reporter.log_step(step, "FAILED", {"error": str(e)})
        if create_project:
            raise
        # interactive mode: the key's roles may not allow managing web apps
        print(f"[Warning] Web config not written: {e}")
        config_path = None

    print(f"\nAll operations completed for: '{customer_name}'.")
    return {"project_id": target_project_id, "key_file": key_out, "database_url": db_url,
            "web_config": str(config_path) if config_path else None, "authorized_domains": authorized_domains}


def generate_project_id(base: str) -> str:
    """A fresh, globally-unique Cloud project id (ids are unique across ALL Google accounts,
    so a fixed default collides the moment it's used once)."""
    return f"{base}-{uuid.uuid4().hex[:8]}"


def setup_account(gmail: str, project_id: str | None = None, name: str | None = None,
                  region: str | None = None, extra_domain: str = "") -> dict:
    """Create and configure the project for `gmail`. Returns project_id, key_file, database_url, web_config."""
    if not EMAIL_RE.match(gmail):
        raise ValueError(f"not a Gmail address: {gmail!r}")
    if not name:
        raise ValueError("a customer name is required")
    global CUSTOMER_GMAIL
    CUSTOMER_GMAIL = gmail
    configure()
    require_master()  # before sign-in and before anything is created
    if not project_id:
        project_id = generate_project_id(setting("PROJECT_ID_PREFIX"))
        print(f"No project id given, using a fresh one: {project_id}")
    return provision(name, project_id.lower(), "", extra_domain, region or setting("RTDB_LOCATION"), True,
                     access_token=gcloud_access_token(gmail), auth_via_console=True)


def list_projects(gmail: str) -> list[dict]:
    """Active Google Cloud projects `gmail` can access, newest first."""
    projects, params = [], {"filter": "lifecycleState:ACTIVE"}
    headers = {"Authorization": f"Bearer {gcloud_access_token(gmail)}"}
    while True:
        page = check(requests.get("https://cloudresourcemanager.googleapis.com/v1/projects",
                                  headers=headers, params=params, timeout=30)).json()
        projects += page.get("projects", [])
        if not page.get("nextPageToken"):
            return sorted(projects, key=lambda p: p.get("createTime", ""), reverse=True)
        params["pageToken"] = page["nextPageToken"]


def ask_project_id(gmail: str) -> str:
    """Offer the account's existing projects for reuse. Returns a project ID, or "" to generate a new one."""
    try:
        projects = list_projects(gmail)
    except Exception as e:  # the list is a convenience; an ID can still be typed
        print(f"[Warning] Could not list existing projects: {e}")
        projects = []
    if projects:
        print(f"\nExisting projects on {gmail}, newest first:")
        for number, project in enumerate(projects, 1):
            print(f"  {number}. {project['projectId']}  \"{project.get('name', '')}\"  "
                  f"created {project.get('createTime', '')[:10]}")
        print("Reuse one only if it is a failed run or belongs to this same customer: setup changes its sign-in "
              "settings.\nEach new project counts toward Google's limit for this account.")
    choices = "a number from the list, " if projects else ""
    while True:
        answer = ask(f"\nCUSTOMER: Firebase project ({choices}a project ID, or blank = create a new one)",
                     required=False)
        if not answer.isdecimal():  # project IDs always start with a letter
            return answer
        if 1 <= int(answer) <= len(projects):
            return projects[int(answer) - 1]["projectId"]
        print("That number is not in the list.")


def run_setup(gmail, project_id, name, region, domain) -> dict:
    """`setup` command: ask for whatever was not passed as a flag."""
    print(ACCOUNTS_HELP)
    configure()
    offer_new_master()
    require_master()  # before asking about the customer
    gmail = gmail or ask("\nCUSTOMER account: the business owner's Gmail (not your ADMIN Gmail)")
    name = name or ask("\nCUSTOMER: business name, used as the Firebase project name")
    if project_id is None:
        if not EMAIL_RE.match(gmail):
            raise ValueError(f"not a Gmail address: {gmail!r}")  # before the sign-in that listing projects needs
        project_id = ask_project_id(gmail)
    region = region or ask("\nCUSTOMER: region for the database", setting("RTDB_LOCATION"))
    if domain is None:
        domain = ask("\nCUSTOMER: their own website, if it also needs sign-in (blank = none)", required=False)
    return setup_account(gmail, project_id, name, region, domain)


def run_interactive():
    print("==================================================")
    print("  Firebase Automated Provisioner & Step Auditor   ")
    print("==================================================\n")

    print(ACCOUNTS_HELP)
    configure()
    offer_new_master()
    require_master()
    customer_name = ask("CUSTOMER: business name")
    target_project_id = ask("CUSTOMER: Firebase project ID").lower()
    target_key_path = ask("CUSTOMER: path to their project's service account JSON key (not your ADMIN key)")
    extra_domain_input = ask("Enter any additional domain/URL (optional)", required=False)
    db_location = ask("Enter Realtime DB location", setting("RTDB_LOCATION"))
    create_project = ask("Create this project if it doesn't exist? [y/N]", required=False).lower() == "y"
    provision(customer_name, target_project_id, target_key_path, extra_domain_input, db_location, create_project)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = p.add_subparsers(dest="command", required=True)
    commands.add_parser("configure", help="Set or change your own settings")

    setup = commands.add_parser("setup", help="Create and configure a project for a customer")
    setup.add_argument("gmail", nargs="?", help="Gmail address that will own the project")
    setup.add_argument("--project-id", help="Project ids are global; blank generates a unique one")
    setup.add_argument("--name", help="Customer / project display name")
    setup.add_argument("--region", help="Realtime Database location")
    setup.add_argument("--domain", help="Additional authorized domain")

    consent = commands.add_parser("consent", help="Add Firebase to an existing Cloud project via the console")
    consent.add_argument("project_id")
    consent.add_argument("--shots", default=str(SHOTS_DIR), help="Directory for step screenshots")

    commands.add_parser("interactive", help="Prompted mode for an existing project")

    a = p.parse_args(sys.argv[1:] or ["setup"])  # plain run: ask everything
    load_env_file()
    if a.command == "configure":
        print(ACCOUNTS_HELP)
        configure(reconfigure=True)
    elif a.command == "setup":
        print(run_setup(a.gmail, a.project_id, a.name, a.region, a.domain))
    elif a.command == "consent":
        add_firebase(a.project_id.lower(), Path(a.shots))
    else:
        run_interactive()


if __name__ == "__main__":
    try:
        main()
    except Exception as err:
        print(f"\n[Terminated on Error]: {err}")
        sys.exit(1)
