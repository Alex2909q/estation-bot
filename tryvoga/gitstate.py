"""Зашифрований стан (підписники) в окремій гілці репозиторію, як у бота «Світло».

Репозиторій публічний, тому стан шифрується AES-GCM ключем, похідним від токена бота.
"""
import base64
import hashlib
import json
import os
import subprocess

FILE = "state.enc"


class GitState:
    def __init__(self, secret, repo=".", branch="tryvoga-state"):
        self.key = hashlib.sha256(("tryvoga-state:" + secret).encode()).digest()
        self.repo, self.branch, self.saved = repo, branch, None

    def _aes(self):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        return AESGCM(self.key)

    def _git(self, *args, data=None):
        who = {f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER")
               for k, v in (("NAME", "tryvoga-bot"), ("EMAIL", "tryvoga@users.noreply.github.com"))}
        return subprocess.run(["git", "-C", self.repo, *args], input=data, env={**os.environ, **who},
                              capture_output=True, check=True, timeout=60).stdout

    def load(self):
        """Рядки підписок. Помилка мережі або ключа зупиняє запуск: інакше порожній стан затер би підписників."""
        if not self._git("ls-remote", "--heads", "origin", self.branch).strip():
            return []
        self._git("fetch", "-q", "--depth=1", "origin", self.branch)
        raw = base64.b64decode(self._git("show", f"FETCH_HEAD:{FILE}"))
        self.saved = self._aes().decrypt(raw[:12], raw[12:], None)
        return json.loads(self.saved)

    def save(self, rows):
        dump = json.dumps(rows).encode()
        if dump == self.saved:
            return
        nonce = os.urandom(12)
        blob = self._git("hash-object", "-w", "--stdin",
                         data=base64.b64encode(nonce + self._aes().encrypt(nonce, dump, None))).decode().strip()
        tree = self._git("mktree", data=f"100644 blob {blob}\t{FILE}\n".encode()).decode().strip()
        commit = self._git("commit-tree", tree, "-m", "state").decode().strip()
        self._git("push", "-q", "--force", "origin", f"{commit}:refs/heads/{self.branch}")
        self.saved = dump
