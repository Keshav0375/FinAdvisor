"""Tests of `kong/entrypoint.sh render` and of the Kong image and compose settings (E2-T5).

Standard library only; no Docker. Every refusal test first renders a good config, so that a missing
or broken entrypoint cannot count as a refusal.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OPENAI = "demo-openai-api-key"
PRIMARY = "demo-kong-llm-key"
NEXT = "demo-kong-llm-next-key"
CHAT = ("answer", "degrade", "aux", "offline")
ROUTES = CHAT + ("embeddings",)
RATE = "KONG_LLM_RATE_LIMIT_PER_MINUTE"
# Arch 12.3, USD per 1M tokens: model, in, cached in, out. llm_ledger stays the spend truth.
TRACED = {
    "answer": ("gpt-6.1-terra", 1.00, 0.05, 5.00),
    "degrade": ("gpt-6-luna", 0.10, 0.01, 0.50),
    "aux": ("gpt-6-luna", 0.10, 0.01, 0.50),
    "offline": ("gpt-6.2-sol", 2.00, 0.10, 10.00),
    "embeddings": ("text-embedding-3-small", 0.02, 0.02, 0),
}
LANGFUSE = {
    "LANGFUSE_HOST": "https://cloud.langfuse.com",
    "LANGFUSE_PUBLIC_KEY": "demo-lf-public",
    "LANGFUSE_SECRET_KEY": "demo-lf-secret",
}
FROM = "FROM kong:3.9.5@sha256:f39e2df1b00f104c8c430f423e6753b669a901da7bb420803524dafdf6594683"


def read(name: str) -> str:
    """Empty text for a missing file, so each test fails on its own assertion."""
    path = ROOT / name
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def instructions() -> list[str]:
    """The Dockerfile instructions, one string each, continuation lines joined."""
    text = re.sub(r"(?m)^[ \t]*#.*\n", "", read("kong/Dockerfile"))
    return [line.strip() for line in re.sub(r"\\\n", " ", text).splitlines() if line.strip()]


def image_env() -> dict[str, str]:
    pairs = [t for i in instructions() if i.startswith("ENV ") for t in shlex.split(i[4:])]
    return dict(pair.split("=", 1) for pair in pairs)


class RenderCase(unittest.TestCase):
    def render(self, **env: str | None) -> tuple[subprocess.CompletedProcess[str], Path]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        out = Path(tmp.name) / "kong.yml"
        values = {"OPENAI_API_KEY": OPENAI, "KONG_LLM_API_KEY": PRIMARY, **env}
        run_env = {"PATH": os.environ["PATH"]}
        run_env.update({k: v for k, v in values.items() if v is not None})
        result = subprocess.run(
            ["sh", "kong/entrypoint.sh", "render", str(out)],
            cwd=ROOT,
            env=run_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        return result, out

    def config(self, **env: str | None) -> dict:
        result, out = self.render(**env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(out.read_text())

    def services(self, **env: str | None) -> dict[str, dict]:
        return {s["name"].removeprefix("llm-"): s for s in self.config(**env)["services"]}

    def plugins(self, service: dict) -> dict[str, dict]:
        (route,) = service["routes"]
        found = {p["name"]: p["config"] for p in route["plugins"]}
        self.assertEqual(len(found), len(route["plugins"]), "a plugin is listed twice")
        return found


class RenderTest(RenderCase):
    def test_routes_and_plugins(self) -> None:
        result, out = self.render(KONG_OFFLINE_ROUTE_ENABLED="true")
        self.assertEqual(result.returncode, 0, result.stderr)
        text = out.read_text()
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)
        config = json.loads(text)
        self.assertNotIn("plugins", config)
        services = {s["name"].removeprefix("llm-"): s for s in config["services"]}
        self.assertEqual(sorted(services), sorted(ROUTES))
        self.assertEqual(len(config["services"]), len(ROUTES))
        for name, service in services.items():
            with self.subTest(route=name):
                self.assertNotIn("plugins", service)
                self.assertEqual(service["retries"], 0)
                self.assertEqual(service["read_timeout"], 65000)
                self.assertEqual(service["write_timeout"], 65000)
                (route,) = service["routes"]
                self.assertEqual(route["paths"], [f"~/llm/{name}$"])
                self.assertEqual(route["methods"], ["POST"])
                self.assertIs(route["response_buffering"], False)
                plugins = self.plugins(service)
                want = {"key-auth", "rate-limiting", "request-transformer", "langfuse-tracer"}
                if name == "embeddings":
                    want.add("ai-proxy")
                self.assertEqual(set(plugins), want)
                auth = plugins["key-auth"]
                self.assertEqual(auth["key_names"], ["apikey"])
                self.assertIs(auth["hide_credentials"], True)
                self.assertIs(auth["key_in_query"], False)
                transform = plugins["request-transformer"]
                self.assertEqual(set(transform), {"remove", "add"})
                removed, added = transform["remove"]["headers"], transform["add"]["headers"]
                if name == "embeddings":
                    self.assertEqual(removed, ["Accept-Encoding"])
                    self.assertEqual(added, ["Accept-Encoding:gzip"])
                else:
                    self.assertEqual(sorted(removed), ["Accept-Encoding", "Authorization"])
                    self.assertEqual(
                        sorted(added),
                        ["Accept-Encoding:identity", f"Authorization:Bearer {OPENAI}"],
                    )
        proxy = self.plugins(services["embeddings"])["ai-proxy"]
        self.assertEqual(proxy["route_type"], "preserve")
        self.assertEqual(proxy["auth"]["header_name"], "Authorization")
        self.assertEqual(proxy["auth"]["header_value"], "{vault://env/fa-openai-auth}")
        self.assertIs(proxy["logging"]["log_payloads"], False)
        for banned in ("ip-restriction", "tls_verify", "preserve_host"):
            self.assertNotIn(banned, text)
        # The four chat Authorization adds asserted above, and nowhere else.
        self.assertEqual(text.count(OPENAI), len(CHAT))
        template = read("kong/kong.yml.tmpl")
        self.assertIn("__OPENAI_API_KEY__", template)
        self.assertNotRegex(template, r"Bearer (?!__OPENAI_API_KEY__)|\bsk-[A-Za-z0-9]")

    def test_blank_key_exits_non_zero(self) -> None:
        self.config()
        bad = "zz-bad key$1"
        cases = [
            (key, value)
            for key in ("OPENAI_API_KEY", "KONG_LLM_API_KEY")
            for value in (None, "", "   ", "REPLACE_ME", bad)
        ]
        cases += [("KONG_LLM_API_KEY_NEXT", "REPLACE_ME"), ("KONG_LLM_API_KEY_NEXT", bad)]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                result, out = self.render(**{key: value})
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0)
                self.assertRegex(result.stderr, rf"\b{key}\b")
                # "REPLACE_ME" is a placeholder the message may name; a key value never shows.
                for secret in (bad, OPENAI, PRIMARY):
                    self.assertNotIn(secret, output)
                self.assertFalse(out.exists())

    def test_debug_log_level_refused(self) -> None:
        for level in ("", "info", "notice", "warn", "error", "crit", "alert", "emerg"):
            with self.subTest(allowed=level):
                self.config(KONG_LOG_LEVEL=level)
        for level in ("debug", "debug ", " debug", "DEBUG", "verbose"):
            with self.subTest(refused=level):
                result, out = self.render(KONG_LOG_LEVEL=level)
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("KONG_LOG_LEVEL", result.stderr)
                self.assertNotIn(OPENAI, output)
                self.assertNotIn(PRIMARY, output)
                self.assertFalse(out.exists())

    def test_placeholder_in_value_refused(self) -> None:
        self.config()
        for name, template in (
            ("ANSWER_MODEL", "{}"),
            ("DEGRADE_MODEL", "{}"),
            ("AUX_MODEL", "{}"),
            ("OFFLINE_MODEL", "{}"),
            ("EMBED_MODEL", "{}"),
            ("OPENAI_UPSTREAM_URL", "http://{}"),
        ):
            for marker in ("__OPENAI_API_KEY__", "__KONG_LLM_API_KEY__"):
                with self.subTest(name=name, marker=marker):
                    result, out = self.render(**{name: template.format(marker)})
                    output = result.stdout + result.stderr
                    self.assertNotEqual(result.returncode, 0)
                    self.assertRegex(result.stderr, rf"\b{name}\b")
                    self.assertNotIn(OPENAI, output)
                    self.assertNotIn(PRIMARY, output)
                    self.assertFalse(out.exists())

    def test_tracer_on_every_route(self) -> None:
        for offline in ("false", "true"):
            services = self.services(KONG_OFFLINE_ROUTE_ENABLED=offline, **LANGFUSE)
            for name, service in services.items():
                with self.subTest(route=name, offline=offline):
                    plugins = self.plugins(service)
                    self.assertEqual(len(plugins), 5 if name == "embeddings" else 4)
                    model, price_in, cached, price_out = TRACED[name]
                    self.assertEqual(
                        plugins["langfuse-tracer"],
                        {
                            "route": name,
                            "model": model,
                            "price_in": price_in,
                            "price_cached_in": cached,
                            "price_out": price_out,
                            "langfuse_host": "https://cloud.langfuse.com",
                            "public_key": "{vault://env/langfuse-public-key}",
                            "secret_key": "{vault://env/langfuse-secret-key}",
                        },
                    )
        other = self.services(ANSWER_MODEL="m-1.2", EMBED_MODEL="e-1")
        self.assertEqual(self.plugins(other["answer"])["langfuse-tracer"]["model"], "m-1.2")
        self.assertEqual(self.plugins(other["embeddings"])["langfuse-tracer"]["model"], "e-1")
        result, _ = self.render(ANSWER_MODEL='a"b')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ANSWER_MODEL", result.stderr)

    def assert_export_off(self, env: dict[str, str | None], named: str) -> None:
        result, out = self.render(**env)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = [line for line in result.stderr.splitlines() if "Langfuse export is off" in line]
        self.assertEqual(len(lines), 1, result.stderr)
        self.assertIn(named, lines[0])
        for service in json.loads(out.read_text())["services"]:
            tracer = self.plugins(service)["langfuse-tracer"]
            self.assertFalse({"langfuse_host", "public_key", "secret_key"} & set(tracer))

    def test_bad_langfuse_host_turns_export_off(self) -> None:
        for value in (
            None,
            "",
            "  ",
            "REPLACE_ME",
            "cloud.langfuse.com",
            "https://",
            "https://u:p@host.example",
            "http://langfuse.example.com",
            "https://x.example/api",
            "https://x.example//",
            "https://x.example?a=1",
            'https://x"y',
            "https://x\\y",
            "https://x|y",
            "https://x&y",
            "https://x\ny",
            "https://__KONG_LLM_API_KEY__",
            "https://h:abc",
            "https://h:",
        ):
            with self.subTest(value=value):
                env = {**LANGFUSE, "LANGFUSE_HOST": value}
                self.assert_export_off(env, "LANGFUSE_HOST")
                if value and value.strip():
                    self.assertNotIn(value, self.render(**env)[0].stderr)

    def test_good_langfuse_host(self) -> None:
        stub = "http://openai-stub:8080"
        for value, upstream, want in (
            ("https://us.cloud.langfuse.com/", None, "https://us.cloud.langfuse.com"),
            ("https://langfuse.example:8443", None, "https://langfuse.example:8443"),
            ("http://langfuse-stub:4318", stub, "http://langfuse-stub:4318"),
        ):
            with self.subTest(value=value):
                env = {**LANGFUSE, "LANGFUSE_HOST": value, "OPENAI_UPSTREAM_URL": upstream}
                for service in self.services(**env).values():
                    self.assertEqual(self.plugins(service)["langfuse-tracer"]["langfuse_host"], want)

    def test_blank_langfuse_key_turns_export_off(self) -> None:
        for key in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
            for value in (None, "", "   ", "REPLACE_ME"):
                with self.subTest(key=key, value=value):
                    self.assert_export_off({**LANGFUSE, key: value}, key)

    def test_debug_log_variables_refused(self) -> None:
        # The image's own KONG_* settings must pass the check.
        self.config(**{k: v for k, v in image_env().items() if k.startswith("KONG_")})
        for name, value in (
            ("KONG_LOG_LEVEL_FILE", "/run/level"),
            ("KONG_NGINX_PROXY_ERROR_LOG", "/dev/stderr debug"),
            ("KONG_NGINX_HTTP_ERROR_LOG", "/dev/stderr debug"),
            ("KONG_NGINX_MAIN_ERROR_LOG", "/dev/stderr debug"),
            ("KONG_NGINX_LOCATION_ERROR_LOG", "/dev/stderr debug"),
            ("KONG_nginx_proxy_error_log", "/dev/stderr debug"),
            ("KONG_PROXY_ERROR_LOG", "/dev/stderr debug;#"),
            ("KONG_PROXY_ERROR_LOG_FILE", "/run/error-log"),
        ):
            with self.subTest(name=name):
                result, out = self.render(**{name: value})
                self.assertNotEqual(result.returncode, 0)
                self.assertRegex(result.stderr, rf"\b{name}\b")
                self.assertNotIn(OPENAI, result.stdout + result.stderr)
                self.assertFalse(out.exists())

    def test_rate_limit(self) -> None:
        spike = re.search(rf"(?m)^{RATE}:\s*(\S+)", read("docs/spikes/S-L1.md"))
        self.assertIsNotNone(spike)
        assert spike is not None
        default = 600 if spike.group(1) == "TBD" else int(spike.group(1))
        for value, want in ((None, default), ("7", 7)):
            services = self.services(KONG_OFFLINE_ROUTE_ENABLED="true", **{RATE: value})
            self.assertEqual(sorted(services), sorted(ROUTES))
            for name, service in services.items():
                with self.subTest(route=name, value=value):
                    limit = self.plugins(service)["rate-limiting"]
                    self.assertEqual((limit["policy"], limit["minute"]), ("local", want))
        self.assertIn(f"{RATE}={default}", read(".env.example").splitlines())
        self.assertIn(f"{RATE}: ${{{RATE}:-{default}}}", read("docker-compose.yml"))
        self.assertIn(f"${{{RATE}:-{default}}}", read("kong/entrypoint.sh"))

    def test_equal_next_key(self) -> None:
        for value, want in ((PRIMARY, 1), (None, 1), ("", 1), ("  ", 1), (NEXT, 2)):
            with self.subTest(next=value):
                (consumer,) = self.config(KONG_LLM_API_KEY_NEXT=value)["consumers"]
                keys = sorted(c["key"] for c in consumer["keyauth_credentials"])
                self.assertEqual(keys, sorted([PRIMARY, NEXT][:want]))

    def test_optional_blocks(self) -> None:
        self.assertIn("offline", self.services(KONG_OFFLINE_ROUTE_ENABLED="true"))
        for value in (None, "", "false", "TRUE", "1"):
            with self.subTest(offline=value):
                services = self.services(KONG_OFFLINE_ROUTE_ENABLED=value)
                self.assertEqual(sorted(services), ["answer", "aux", "degrade", "embeddings"])

        for url in (None, "http://openai-stub:8080"):
            with self.subTest(upstream=url):
                services = self.services(OPENAI_UPSTREAM_URL=url)
                base = url or "https://api.openai.com"
                for name in ("answer", "degrade", "aux"):
                    self.assertEqual(services[name]["url"], f"{base}/v1/chat/completions")
                options = self.plugins(services["embeddings"])["ai-proxy"]["model"]["options"]
                self.assertEqual(options.get("upstream_url"), url and f"{url}/v1/embeddings")

        for url in ('http://x"y', "ftp://x", "openai-stub:8080", "http://x/path"):
            with self.subTest(bad=url):
                result, out = self.render(OPENAI_UPSTREAM_URL=url)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("OPENAI_UPSTREAM_URL", result.stderr)
                self.assertFalse(out.exists())


class SettingsTest(RenderCase):
    def test_body_size(self) -> None:
        proxy = self.plugins(self.services()["embeddings"])["ai-proxy"]
        self.assertEqual(proxy["max_request_body_size"], 1048576)
        env = image_env()
        self.assertEqual(env.get("KONG_NGINX_HTTP_CLIENT_MAX_BODY_SIZE"), "1m")
        self.assertEqual(env.get("KONG_NGINX_HTTP_CLIENT_BODY_BUFFER_SIZE"), "1m")
        files = sorted(ROOT.glob("docker-compose*.yml"))
        files.append(ROOT / "tests/kong/docker-compose.stub.yml")
        for path in files:
            text = path.read_text()
            self.assertNotIn("KONG_NGINX_", text, path.name)
            self.assertNotIn("KONG_ADMIN_", text, path.name)

    def test_compose_model_env(self) -> None:
        block = re.search(
            r"(?ms)^  kong:\n(.*?)(?=^ {0,2}[^ #\n]|\Z)", read("docker-compose.yml")
        )
        self.assertIsNotNone(block, "docker-compose.yml has no kong service")
        assert block is not None
        lines = [line.strip() for line in block.group(1).splitlines()]
        for name, model in (
            ("ANSWER_MODEL", "gpt-6.1-terra"),
            ("DEGRADE_MODEL", "gpt-6-luna"),
            ("AUX_MODEL", "gpt-6-luna"),
            ("OFFLINE_MODEL", "gpt-6.2-sol"),
            ("EMBED_MODEL", "text-embedding-3-small"),
        ):
            self.assertIn(f"{name}: ${{{name}:-{model}}}", lines)

    def test_compose_langfuse_env(self) -> None:
        compose = [line.strip() for line in read("docker-compose.yml").splitlines()]
        for name in LANGFUSE:
            self.assertIn(f"{name}: ${{{name}:-}}", compose)

    def test_image_settings(self) -> None:
        found = instructions()
        self.assertIn(
            "COPY --chmod=0755 plugins/langfuse-tracer "
            "/usr/local/share/lua/5.1/kong/plugins/langfuse-tracer",
            found,
        )
        self.assertEqual([i for i in found if i.startswith("FROM ")], [FROM])
        env = image_env()
        for name, value in (
            ("KONG_NGINX_PROXY_PROXY_SSL_VERIFY", "on"),
            (
                "KONG_NGINX_PROXY_PROXY_SSL_TRUSTED_CERTIFICATE",
                "/etc/ssl/certs/ca-certificates.crt",
            ),
            ("KONG_NGINX_PROXY_PROXY_SSL_VERIFY_DEPTH", "5"),
            ("KONG_PROXY_ACCESS_LOG", "off"),
            ("KONG_ANONYMOUS_REPORTS", "off"),
            ("KONG_NGINX_LOCATION_ERROR_LOG", "logs/error.log crit"),
            ("KONG_ADMIN_LISTEN", "off"),
            ("KONG_PLUGINS", "bundled,langfuse-tracer"),
            ("KONG_PROXY_LISTEN", "0.0.0.0:8000"),
            ("KONG_STATUS_LISTEN", "0.0.0.0:8100"),
        ):
            self.assertEqual(env.get(name), value, name)
        runs = [i for i in found if i.startswith("RUN ")]
        self.assertEqual(len(runs), 1)
        self.assertIn("--only-upgrade login passwd", runs[0])
        self.assertIn("rm -rf /var/lib/apt/lists/*", runs[0])
        order = [i for i in found if i.startswith(("USER ", "RUN "))]
        self.assertEqual(order, ["USER root", runs[0], "USER kong"])


if __name__ == "__main__":
    unittest.main()
