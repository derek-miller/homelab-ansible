"""Post each playbook run's start and finish to Discord, and mark it in Grafana.

Enabled in ansible.cfg, so every playbook posts, from CI and from a laptop
alike. Its settings are inventory variables, read once for the first play
from the first host that play targets (or localhost), so group_vars/all
holds them for every inventory:

  deploy_notify_webhook_url   Discord webhook; empty posts nothing.
  deploy_notify_grafana_url   Grafana base URL; with the token, the run is
  deploy_notify_grafana_token an annotation tagged "deploy" from start to finish.

Check-mode runs post nothing, and DEPLOY_NOTIFY=0 in the environment turns it
off for one run. A post that fails only warns: it never fails the run.
"""

import atexit
import getpass
import json
import os
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.request

from ansible import context
from ansible.plugins.callback import CallbackBase
from ansible.template import Templar

DOCUMENTATION = """
name: deploy_notify
type: notification
short_description: post playbook start and finish to Discord and Grafana
description:
  - Posts a start and a finish message for every playbook run to a Discord webhook,
    and records the run as a Grafana annotation.
requirements:
  - enable in ansible.cfg (callbacks_enabled)
"""

# The alerts channel's triage bot keys on this name and footer: posts carrying
# them are context for it, never notices to answer.
USERNAME = "Ansible"
FOOTER = "homelab-ansible deploy"

COLORS = {
    "started": 0x2563EB,
    "succeeded": 0x16A34A,
    "failed": 0xDC2626,
    "interrupted": 0xEA580C,
}
TIMEOUT = 10
# Seconds to wait before each retry of a Discord post; a 429's retry_after wins, capped at RETRY_CAP.
RETRIES = (2, 5)
RETRY_CAP = 15
MAX_FAILURES = 10


def _git(*args):
    try:
        return subprocess.run(
            ("git",) + args, capture_output=True, text=True, timeout=5, check=True
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _duration(seconds):
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {seconds}s"
    return f"{seconds}s"


def _hosts(count):
    return f"{count} host" if count == 1 else f"{count} hosts"


def _clip(text, limit):
    return text if len(text) <= limit else text[: limit - 1] + "…"


class CallbackModule(CallbackBase):
    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = "notification"
    CALLBACK_NAME = "deploy_notify"
    CALLBACK_NEEDS_ENABLED = True

    def __init__(self):
        super().__init__()
        self._playbook = None
        self._configured = False
        self._webhook = ""
        self._grafana_url = ""
        self._grafana_token = ""
        self._annotation_id = None
        self._started = None
        self._finished = False
        self._failures = {}
        self._run = {}
        self._pid = os.getpid()
        atexit.register(self._on_exit)

    # Settings and context

    def _configure(self, play):
        """Read the settings from the inventory once, for the first play."""
        self._configured = True
        if os.environ.get("DEPLOY_NOTIFY", "1") == "0" or context.CLIARGS.get("check"):
            return
        try:
            manager = play.get_variable_manager()
            inventory = manager._inventory
            hosts = inventory.get_hosts(play.hosts) or inventory.get_hosts("all")
            host = hosts[0] if hosts else inventory.localhost
            variables = manager.get_vars(play=play, host=host)
            templar = Templar(loader=manager._loader, variables=variables)

            def read(name):
                if name not in variables:
                    return ""
                return str(templar.template(variables[name]) or "").strip()

            self._webhook = read("deploy_notify_webhook_url")
            self._grafana_url = read("deploy_notify_grafana_url").rstrip("/")
            self._grafana_token = read("deploy_notify_grafana_token")
        except Exception as e:  # noqa: BLE001 - a notifier must never fail the run
            # The exception's text can hold a rendered value, so name only its type.
            self._display.warning(f"deploy_notify: could not read its settings ({type(e).__name__})")

    def _describe_run(self):
        args = context.CLIARGS
        tags = [t for t in args.get("tags") or () if t != "all"]
        skip_tags = list(args.get("skip_tags") or ())
        commit = _git("rev-parse", "--short", "HEAD")
        if commit and _git("status", "--porcelain", "--untracked-files=no"):
            commit += " (with local changes)"
        if os.environ.get("GITHUB_ACTIONS") == "true":
            server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
            repo = os.environ.get("GITHUB_REPOSITORY", "")
            run_url = f"{server}/{repo}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}"
            who = os.environ.get("GITHUB_ACTOR", "GitHub Actions")
            event = os.environ.get("GITHUB_EVENT_NAME", "")
            suffix = f" ({event})" if event else ""
            where = f"[GitHub Actions]({run_url}){suffix}"
            where_plain = f"GitHub Actions{suffix} {run_url}"
            sha = os.environ.get("GITHUB_SHA", "")
            if sha and repo:
                commit = f"[{sha[:7]}]({server}/{repo}/commit/{sha})"
        else:
            who = getpass.getuser()
            where = where_plain = f"local, on {socket.gethostname().split('.')[0]}"
        self._run = {
            "who": who,
            "where": where,
            "where_plain": where_plain,
            "limit": args.get("subset") or "all",
            "tags": ", ".join(tags) or "all",
            "skip_tags": ", ".join(skip_tags),
            "commit": commit,
        }

    def _fields(self):
        run = self._run
        fields = [
            {"name": "Run by", "value": run["who"], "inline": True},
            {"name": "From", "value": run["where"], "inline": True},
            {"name": "Limit", "value": _clip(run["limit"], 1024), "inline": True},
            {"name": "Tags", "value": _clip(run["tags"], 1024), "inline": True},
        ]
        if run["skip_tags"]:
            fields.append({"name": "Skip tags", "value": _clip(run["skip_tags"], 1024), "inline": True})
        if run["commit"]:
            fields.append({"name": "Commit", "value": run["commit"], "inline": True})
        return fields

    # Posting

    def _request(self, method, url, body, headers=None):
        request = urllib.request.Request(
            url,
            data=json.dumps(body).encode(),
            method=method,
            headers={"Content-Type": "application/json", "User-Agent": "deploy-notify", **(headers or {})},
        )
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            raw = response.read()
            return json.loads(raw) if raw else {}

    def _discord(self, state, description, extra_fields=()):
        if not self._webhook:
            return
        embed = {
            "title": f"Deploy {state}: {self._playbook}",
            "description": description,
            "color": COLORS[state],
            "fields": self._fields() + list(extra_fields),
            "footer": {"text": FOOTER},
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        body = {"username": USERNAME, "embeds": [embed], "allowed_mentions": {"parse": []}}
        for attempt in range(len(RETRIES) + 1):
            try:
                self._request("POST", self._webhook, body)
                return
            except Exception as e:  # noqa: BLE001
                error = e
                if isinstance(e, urllib.error.HTTPError) and 400 <= e.code < 500 and e.code != 429:
                    break
                if attempt == len(RETRIES):
                    break
                delay = RETRIES[attempt]
                if isinstance(e, urllib.error.HTTPError) and e.code == 429:
                    try:
                        delay = float(json.loads(e.read()).get("retry_after", delay))
                    except Exception:  # noqa: BLE001
                        pass
                time.sleep(min(delay, RETRY_CAP))
        # Never echo the URL: it is the webhook's secret.
        self._display.warning(f"deploy_notify: Discord post failed ({type(error).__name__})")

    def _grafana(self, text, tags, end=False):
        if not (self._grafana_url and self._grafana_token):
            return
        headers = {"Authorization": f"Bearer {self._grafana_token}"}
        now = int(time.time() * 1000)
        try:
            if end and self._annotation_id:
                self._request(
                    "PATCH",
                    f"{self._grafana_url}/api/annotations/{self._annotation_id}",
                    {"timeEnd": now, "text": text, "tags": tags},
                    headers,
                )
            else:
                body = {"time": int(self._started * 1000) if end else now, "text": text, "tags": tags}
                if end:
                    body["timeEnd"] = now
                self._annotation_id = self._request(
                    "POST", f"{self._grafana_url}/api/annotations", body, headers
                ).get("id")
        except Exception as e:  # noqa: BLE001
            self._display.warning(f"deploy_notify: Grafana annotation failed ({type(e).__name__})")

    def _tags(self, state):
        source = "ci" if os.environ.get("GITHUB_ACTIONS") == "true" else "local"
        return ["deploy", os.path.splitext(self._playbook)[0], source, state]

    def _summary(self):
        run = self._run
        return f"{self._playbook} by {run['who']} ({run['where_plain']}), limit {run['limit']}, tags {run['tags']}"

    def _enabled(self):
        return bool(self._webhook or (self._grafana_url and self._grafana_token))

    def _finish(self, state, description, extra_fields=()):
        # Workers are forks of this process and inherit its handlers.
        if self._finished or self._started is None or os.getpid() != self._pid:
            return
        self._finished = True
        if not self._enabled():
            return
        took = _duration(time.time() - self._started)
        self._discord(state, f"{description} after {took}.", extra_fields)
        self._grafana(f"Deploy {state} after {took}: {self._summary()}", self._tags(state), end=True)

    # Events

    def v2_playbook_on_start(self, playbook):
        self._playbook = os.path.basename(playbook._file_name)

    def v2_playbook_on_play_start(self, play):
        if self._configured:
            return
        self._configure(play)
        if not self._enabled():
            return
        self._started = time.time()
        self._describe_run()
        self._catch_sigterm()
        self._discord("started", "Hosts in the limit may restart or briefly drop out until it finishes.")
        self._grafana(f"Deploy started: {self._summary()}", self._tags("started"))

    def _record_failure(self, result, unreachable=False):
        host = result._host.get_name()
        if host not in self._failures:
            what = "unreachable" if unreachable else result._task.get_name()
            self._failures[host] = what

    def v2_runner_on_failed(self, result, ignore_errors=False):
        if not ignore_errors:
            self._record_failure(result)

    def v2_runner_on_unreachable(self, result):
        self._record_failure(result, unreachable=True)

    def v2_playbook_on_stats(self, stats):
        failed = sorted(set(stats.failures) | set(stats.dark))
        if not failed:
            self._finish("succeeded", f"{_hosts(len(stats.processed))} done")
            return
        lines = []
        for host in failed[:MAX_FAILURES]:
            what = self._failures.get(host, "failed")
            if host in stats.dark and what != "unreachable":
                what += " (unreachable)"
            lines.append(f"**{host}**: {what}")
        if len(failed) > MAX_FAILURES:
            lines.append(f"…and {len(failed) - MAX_FAILURES} more")
        self._finish(
            "failed",
            f"{len(failed)} of {_hosts(len(stats.processed))} failed",
            [{"name": "Failed hosts", "value": _clip("\n".join(lines), 1024), "inline": False}],
        )

    def _catch_sigterm(self):
        # The task queue manager's own handler re-kills the process with SIGTERM,
        # which skips atexit, so post the finish first and then hand over to it.
        previous = signal.getsignal(signal.SIGTERM)

        def handler(signum, frame):
            self._finish("interrupted", "Terminated before it finished")
            if callable(previous):
                previous(signum, frame)
            else:
                signal.signal(signum, signal.SIG_DFL)
                os.kill(os.getpid(), signum)

        signal.signal(signal.SIGTERM, handler)

    def _on_exit(self):
        # No stats means the run stopped early: Ctrl-C, or an error that ended ansible-playbook.
        self._finish("interrupted", "Stopped before it finished")
