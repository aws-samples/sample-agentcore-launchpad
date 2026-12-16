"""Two independent, fresh loopback sites. Only synthetic data. Stops at review."""

import json
import os
import socket
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import ProxyHandler, build_opener

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def start(index, root, stack):
    folder = root / str(index)
    folder.mkdir(mode=0o700)
    api = f"http://127.0.0.1:{8030 + index}"
    frontend = f"http://127.0.0.1:{5210 + index}"
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(folder),
        "LANG": "C.UTF-8",
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_CONFIG_FILE": os.devnull,
        "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
        "AWS_ENDPOINT_URL": "http://127.0.0.1:1",
        "REFUND_LOCAL_TEST": "1",
        "LAUNCHPAD_API": api,
        "UV_OFFLINE": "true",
        "HTTPS_PROXY": "http://127.0.0.1:1",
        "HTTP_PROXY": "http://127.0.0.1:1",
        "NO_PROXY": "127.0.0.1,localhost",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    backend = subprocess.Popen(
        [sys.executable, str(HERE / "local_fixture.py"), str(index), str(folder)],
        cwd=ROOT / "backend",
        env=env,
    )
    stack.callback(stop, backend)
    vite = subprocess.Popen(
        [
            "node",
            "node_modules/vite/bin/vite.js",
            "--host",
            "127.0.0.1",
            "--port",
            str(5210 + index),
            "--strictPort",
        ],
        cwd=ROOT / "frontend",
        env=env,
    )
    stack.callback(stop, vite)
    opener = build_opener(ProxyHandler({}))
    for _ in range(120):
        if backend.poll() is not None or vite.poll() is not None:
            raise RuntimeError("Local fixture failed to start")
        try:
            with opener.open(api + "/api/local-fixture", timeout=1) as response:
                assert json.load(response) == {"synthetic": "ab"[index - 1]}
            with opener.open(frontend + "/api/local-fixture", timeout=1) as response:
                assert json.load(response) == {"synthetic": "ab"[index - 1]}
            return frontend
        except OSError:
            time.sleep(0.5)
    raise TimeoutError("Local fixture unreachable")


def walk(browser, index, url, root, shots):
    file = root / "refund-recipe.json"
    context = browser.new_context(
        accept_downloads=True,
        locale="zh-CN",
        viewport={"width": 1360, "height": 1060},
        service_workers="block",
    )
    page = context.new_page()
    failed = []
    # Delay the second site's default until after import. The first site gets
    # the default immediately and exercises an explicit selection and exit.
    profiles = [
        dict(id="np-default", name="Default lab VPC", allowed=True, is_default=True, status="ok"),
        dict(id="np-choice", name="Selected lab VPC", allowed=True, is_default=False, status="ok"),
    ]
    for profile in profiles:
        profile.update(subnet_ids=["subnet-a", "subnet-b"], security_group_ids=["sg-demo"])
    waiting = []
    delay = index == 2

    def request(route):
        if route.request.url.startswith(url + "/") and route.request.method == "GET":
            if "/api/network-profiles" in route.request.url:
                if delay:
                    waiting.append(route)
                else:
                    route.fulfill(json={"profiles": profiles})
                return
            route.continue_()
        else:
            failed.append("non-local or write")
            route.abort()

    context.route("**/*", request)
    page.on(
        "response",
        lambda response: failed.append(response.status) if response.status >= 400 else None,
    )
    page.on("pageerror", lambda error: failed.append(type(error).__name__))
    test = page.get_by_test_id
    page.set_default_timeout(15000)

    def shot(name):
        test("refund-card").screenshot(path=str(shots / (name + ".png")))

    try:
        page.goto(url + "/v2/agents?view=new&method=zip_runtime", wait_until="domcontentloaded")
        test("v2-agent-project").click()
        page.get_by_role("option").filter(has_text="Refund lab").first.click()
        test("refund-card").wait_for()
        if index == 1:
            page.wait_for_load_state("networkidle")
            test("refund-apply").click()
            profile = test("v2-agent-network-profile")
            profile.get_by_text("Default lab VPC", exact=False).first.wait_for()
            profile.click()
            page.get_by_role("option").filter(has_text="Selected lab VPC").first.click()
            test("refund-leave").click()
            test("refund-apply").click()
            profile.get_by_text("Selected lab VPC", exact=False).first.wait_for()
            assert test("refund-context").is_disabled()
            test("refund-agent-identity").check()
            test("refund-context").select_option(value="ac-new-a")
            with page.expect_download() as event:
                test("refund-export").click()
            event.value.save_as(file)
            raw = file.read_bytes()
            offline = root / "offline-recipe.json"
            subprocess.run(
                [sys.executable, str(HERE.parent / "export_template.py"), "--recipe", str(offline)],
                cwd=ROOT / "backend",
                check=True,
            )
            assert offline.read_bytes() == raw
            assert json.loads(raw)["format"] == "2.1"
            assert not any(
                x in raw
                for x in (
                    b"np-choice",
                    b"ac-new-a",
                    b"shop-a",
                    b"aaaaaaaaaaaa",
                    b"arn:",
                    b"approvedVersion",
                    b"runtime_tools.py",
                    b"1" * 12,
                )
            )
            (shots / "refund-recipe.json").write_bytes(raw)
            shot("export")
        else:
            test("refund-input").set_input_files(str(file))
            test("refund-context").wait_for()
            assert test("refund-context").input_value() == ""
            assert waiting
            delay = False
            for route in waiting:
                route.fulfill(json={"profiles": profiles})
            test("v2-agent-network-profile").wait_for()
            test("refund-context").locator("option[value=ac-new-b]").wait_for(state="attached")
            assert test("refund-context").locator("option").all_inner_texts()[1:] == [
                "Student Context B"
            ]
            legacy = json.loads(file.read_bytes())
            legacy["format"] = "2.0"
            test("refund-input").set_input_files(
                {
                    "name": "different-version.json",
                    "mimeType": "application/json",
                    "buffer": (json.dumps(legacy, ensure_ascii=False, indent=2) + "\n").encode(),
                }
            )
            page.get_by_text("文件已拒绝", exact=False).first.wait_for()
            assert test("refund-context").input_value() == ""
            for key, val in (
                ("account", "foreign"),
                ("token", "forbidden"),
                ("approved", True),
                ("code", "print(1)"),
                ("gateway_id", "foreign"),
                ("env", {"hidden": "bad"}),
            ):
                altered = json.loads(file.read_bytes())
                altered["runtime"][key] = val
                test("refund-input").set_input_files(
                    {
                        "name": "bad.json",
                        "mimeType": "application/json",
                        "buffer": json.dumps(altered).encode(),
                    }
                )
                page.get_by_text("文件已拒绝", exact=False).first.wait_for()
                assert test("refund-context").input_value() == ""
                if key == "code":
                    shot("reject")
                test("refund-input").set_input_files(str(file))
                page.get_by_text("模板已校验", exact=False).first.wait_for()
            assert test("refund-context").is_disabled()
            test("refund-agent-identity").check()
            test("refund-context").select_option(value="ac-new-b")
            shot("rebound")
        test("v2-agent-wizard-next").click()
        test("v2-agent-wizard-submit").wait_for()
        body = page.locator("body").inner_text()
        assert all(
            t in body
            for t in (
                "np-choice" if index == 1 else "np-default",
                "Strands Harness",
                "check_private_sample",
                "refund",
                "Student Context " + "AB"[index - 1],
            )
        )
        assert "calculator" not in body and not failed, failed
        print(f"Local site {index}: review reached. No writes or failed browser requests.")
    finally:
        context.close()


def main(shots):
    if (ROOT / "config/launchpad.yaml").exists():
        raise SystemExit("Use a fresh checkout")
    shots.mkdir(parents=True, exist_ok=False)
    for port in [8031, 8032, 5211, 5212]:
        with socket.socket() as s:
            s.bind(("127.0.0.1", port))
    with TemporaryDirectory() as tmp, ExitStack() as stack:
        root = Path(tmp)
        urls = [start(i, root, stack) for i in [1, 2]]
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                headless=True,
                args=[
                    "--disable-background-networking",
                    "--disable-component-update",
                    "--host-resolver-rules=MAP * ~NOTFOUND,EXCLUDE 127.0.0.1",
                ],
            )
            try:
                for i, url in enumerate(urls, 1):
                    walk(browser, i, url, root, shots)
            finally:
                browser.close()


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
