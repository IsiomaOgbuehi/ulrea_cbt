"""
Candidates signing in at the start of an exam (the auth service).

Signing in checks a hashed answer, which costs CPU: thousands of sign-ins in a
few minutes is its own load. Uses real staging student accounts from a CSV with
columns access_code,answer (create them with the bulk student upload).

  LOADTEST_LOGINS=logins.csv uv run --with locust==2.32.4 \\
      locust -f loadtest/locust_login.py --host https://auth-staging.example --users 2000 --spawn-rate 100
"""
import csv
import os
from collections.abc import Iterator
from itertools import cycle
from threading import Lock

from locust import FastHttpUser, between, task

# Every simulated candidate comes from this one machine, so they look like one
# school network: raise RATE_LIMIT_PER_NETWORK_PER_MINUTE on staging (or set it
# to 0) for the run, or the per-network limit is what you end up measuring.
HEADERS: dict[str, str] = (
    {"X-Juwazi-Proxy": os.environ["LOADTEST_PROXY_SECRET"]} if os.environ.get("LOADTEST_PROXY_SECRET") else {}
)

_lock = Lock()
_accounts: Iterator[dict[str, str]] | None = None


def _next() -> dict[str, str]:
    global _accounts
    with _lock:
        if _accounts is None:
            with open(os.environ.get("LOADTEST_LOGINS", "logins.csv")) as f:
                _accounts = cycle(list(csv.DictReader(f)))
        return next(_accounts)


class SigningIn(FastHttpUser):
    wait_time = between(30, 90)        # each simulated candidate signs in again now and then

    @task
    def sign_in(self) -> None:
        acc = _next()
        r = self.client.post(
            "/api/v1/users/student/login",
            json={"access_code": acc["access_code"], "favorite_answer": acc["answer"]},
            name="student sign-in", headers=HEADERS,
        )
        if r.status_code == 200:
            refresh = r.json().get("refresh_token")
            if refresh:
                self.client.post("/api/v1/auth/token/refresh", json={"refresh_token": refresh}, name="refresh token",
                                 headers=HEADERS)
