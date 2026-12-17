"""One git repository per product, created by the harness under its own bot identity.

Hosting (first that is configured wins):
  GITHUB_TOKEN + GITHUB_OWNER  -> repos and issues on GitHub under the bot account
  SIMHOURS_GIT_REMOTE          -> sandbox: push to that remote (issues are kept in issues.jsonl)
  neither                      -> local repos only
"""
import json
import logging
import os
import subprocess
from pathlib import Path

import requests

log = logging.getLogger("git")
BOT_NAME = os.getenv("BOT_NAME", "factory-bot")
BOT_EMAIL = os.getenv("BOT_EMAIL", "factory-bot@users.noreply.github.com")


def git(cwd, *args, check=True):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()[:300]}")
    return r.stdout.strip()


class Hosting:
    def __init__(self):
        self.token = os.getenv("GITHUB_TOKEN")
        self.owner = os.getenv("GITHUB_OWNER")
        self.remote = os.getenv("SIMHOURS_GIT_REMOTE")
        self.gh = bool(self.token and self.owner)

    def _h(self):
        return {"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json"}

    def setup(self, repo):
        if self.gh:
            r = requests.post("https://api.github.com/user/repos", headers=self._h(), timeout=30,
                              json={"name": repo.name, "private": os.getenv("GITHUB_PRIVATE", "1") == "1",
                                    "description": "Created by the delivery harness"})
            if r.status_code not in (201, 422):
                log.warning("GitHub create repo failed: %s %s", r.status_code, r.text[:200])
            url = f"https://{self.token}@github.com/{self.owner}/{repo.name}.git"
        elif self.remote:
            url = self.remote if self.remote.endswith(".git") else f"{self.remote.rstrip('/')}/{repo.name}.git"
        else:
            return
        if "origin" in git(repo.path, "remote").split():
            git(repo.path, "remote", "set-url", "origin", url)
        else:
            git(repo.path, "remote", "add", "origin", url)

    def web_url(self, repo):
        return f"https://github.com/{self.owner}/{repo.name}" if self.gh else None

    def issue(self, repo, title, body):
        if not self.gh:
            return None
        r = requests.post(f"https://api.github.com/repos/{self.owner}/{repo.name}/issues",
                          headers=self._h(), json={"title": title, "body": body}, timeout=30)
        return r.json().get("number") if r.status_code == 201 else None

    def push(self, repo):
        if not (self.gh or self.remote):
            return
        ref = "main" if self.gh else f"refs/heads/{repo.name}"
        r = subprocess.run(["git", "push", "-f", "origin", f"HEAD:{ref}"], cwd=repo.path, capture_output=True, text=True)
        if r.returncode != 0:
            log.warning("push failed for %s: %s", repo.name, r.stderr.strip()[:300])


class Repo:
    def __init__(self, path, name, hosting):
        self.path, self.name, self.h = Path(path), name, hosting
        self.path.mkdir(parents=True, exist_ok=True)
        if not (self.path / ".git").exists():
            git(self.path, "init", "-b", "main")
        git(self.path, "config", "user.name", BOT_NAME)
        git(self.path, "config", "user.email", BOT_EMAIL)
        hosting.setup(self)

    def issue(self, title, body=""):
        f = self.path / "issues.jsonl"
        n = len(f.read_text(encoding="utf-8").splitlines()) + 1 if f.exists() else 1
        gh = self.h.issue(self, title, body)
        n = gh or n
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"number": n, "title": title, "body": body}) + "\n")
        return n

    def commit(self, files, subject, issue, run_id, ledger_id=None, extra=""):
        for rel, content in files.items():
            p = self.path / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content if isinstance(content, str) else json.dumps(content, indent=1, default=str),
                         encoding="utf-8")
        git(self.path, "add", "-A")
        body = f"Issue: #{issue}\nRun: {run_id}\nLedger: {ledger_id}\n{extra}".strip()
        args = ["commit", "-m", f"#{issue} {subject}", "-m", body]
        if not git(self.path, "status", "--porcelain"):
            args.append("--allow-empty")
        git(self.path, *args)
        sha = git(self.path, "rev-parse", "HEAD")
        self.h.push(self)
        return sha

    def tag(self, name):
        git(self.path, "tag", "-f", name)

    def url(self):
        return self.h.web_url(self)
