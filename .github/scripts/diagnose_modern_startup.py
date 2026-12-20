#!/usr/bin/env python3
"""Compare a frozen official QQ APK with one temporary ModernQQ build."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from zipfile import ZipFile

import ci_modules as ci
import ci_presets as presets
from classic_diagnostic_inputs import fetch_modules


PACKAGE = "com.tencent.mobileqq"
OFFICIAL_HASH = "d06888125501b022828e30608679e671b1996372f13704f29cb8aa6ffbc4c733"
MODULE_HASH = "9f65f18790f893a333b4c46fbbe173197e332e70657f4d132eea14506a1b4331"
PATCHER_HASH = "d238fdc414d121b7fa454d8b4ccf420df3a8c97d563761861ff92bd9c5da2165"
OFFICIAL_SIGNER = "ea6e97ad6c34f7039a9c6daba732c97d0e098e83ede2b4d52c76eb0184ac7a38"
MODULE_SIGNER = "6eb546daf2edb839e8c9e5b5d539b944278a419598b629faab4904f31ff6c7c3"
DIAGNOSTIC_SIGNER = "c081890cf2a1adf13e56d7b50a4f3d8edb35b7c46d6ccc732dd997b7e433be1d"
IMAGES = ("system-images;android-35;google_apis;x86_64", "system-images;android-34;google_apis;x86_64")
SERIAL = "emulator-5554"


class DiagnosticError(RuntimeError):
    pass


class EnvironmentUnavailable(DiagnosticError):
    pass


def run(*command, timeout=20, input_text=None):
    return subprocess.run(command, timeout=timeout, input=input_text, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False)


def adb(*arguments, timeout=20):
    return run("adb", "-s", SERIAL, *arguments, timeout=timeout)


def build(directory):
    original = directory / "QQ-9.5.0.apk"
    patcher = directory / "LSPatch.jar"
    host, = ci.resolve_qq()
    if (host["version"], host["digest"], host["size"]) != ("9.5.0", "sha256:" + OFFICIAL_HASH, 409594976):
        raise DiagnosticError("Tencent metadata differs from the frozen diagnostic input")
    ci.download(host["url"], original, "Official QQ", host["digest"], host["size"], validate=ci.validate_apk)
    if os.environ.get("DIAGNOSTIC_CHANNEL") == "classic":
        modules = fetch_modules(directory)
    else:
        module = directory / "ModernQQ.apk"
        ci.download("https://github.com/HaperWu/ModernQQ/releases/download/29-1.0.3/ModernQQ-v1.0.3.apk",
                    module, "ModernQQ", "sha256:" + MODULE_HASH, 4874229, validate=ci.validate_apk)
        modules = [(module, MODULE_HASH, MODULE_SIGNER, "io.github.haperwu.modernqq")]
    ci.download("https://github.com/JingMatrix/LSPatch/releases/download/v1.2/lspatch-v1.2-487-release.jar",
                patcher, "LSPatch", "sha256:" + PATCHER_HASH, 12106851)
    if ci.apk_package(original) != PACKAGE or any(ci.apk_package(module) != package for module, _, _, package in modules):
        raise DiagnosticError("Input package ID differs from the diagnostic recipe")

    patcher_log = directory / "patcher.log"
    with patcher_log.open("w") as log:
        result = subprocess.run(["java", "-jar", patcher, original, "-m", ",".join(str(row[0]) for row in modules),
                                 "-l", "0", "-o", directory],
                                stdout=log, stderr=subprocess.STDOUT, timeout=120, check=False)
    if result.returncode:
        message = re.search(r"\b(java\.[\w.$]+(?:Error|Exception))\b", patcher_log.read_text(errors="replace"))
        if message:
            print(f"Patcher exception: {message.group(1)}")
        raise DiagnosticError(f"Diagnostic packaging failed with exit {result.returncode}")
    candidate, = directory.glob("*-lspatched.apk")
    signer = Path(os.environ["ANDROID_HOME"]) / "build-tools" / "35.0.0" / "apksigner"
    if not signer.is_file():
        raise DiagnosticError("Pinned Android Build Tools 35.0.0 apksigner is unavailable")
    if presets.signing_digest(original, signer) != OFFICIAL_SIGNER:
        raise DiagnosticError("Official package signer differs from the frozen original")
    if any(presets.signing_digest(module, signer) != certificate for module, _, certificate, _ in modules):
        raise DiagnosticError("Module signer differs from the frozen official release")
    candidate_signer = presets.signing_digest(candidate, signer)
    if candidate_signer != DIAGNOSTIC_SIGNER or ci.apk_package(candidate) != PACKAGE:
        raise DiagnosticError("Unexpected diagnostic package identity")
    if presets.embedded_original_sha256(candidate, original.stat().st_size) != OFFICIAL_HASH:
        raise DiagnosticError("Embedded original differs from the frozen original")
    with ZipFile(candidate) as archive:
        config = json.loads(archive.read("assets/lspatch/config.json"))
        if config.get("sigBypassLevel") != 0:
            raise DiagnosticError("Diagnostic package did not disable runtime signature bypass")
        embedded = sorted(hashlib.sha256(archive.read(name)).hexdigest() for name in archive.namelist()
                          if name.startswith("assets/lspatch/modules/") and name.endswith(".apk"))
        if embedded != sorted(row[1] for row in modules):
            raise DiagnosticError("Embedded modules differ from the frozen diagnostic recipe")
        loader = hashlib.sha256(archive.read(presets.LOADER_ENTRY)).hexdigest()
    if loader != presets.loader_sha256(patcher):
        raise DiagnosticError("Embedded loader differs from the verified patcher")
    print(f"DIAGNOSTIC_BUILD_VERIFIED size={candidate.stat().st_size} sha256={ci.sha256(candidate)} "
          f"certificate_sha256={candidate_signer} loader_sha256={loader} signature_bypass=disabled")


@contextmanager
def emulator(binary, directory, name):
    memory = os.environ.get("MQGA_AVD_MEMORY_MIB", "3072")
    cores = os.environ.get("MQGA_AVD_CORES", "2")
    with (directory / "emulator.log").open("w") as log:
        process = subprocess.Popen([binary, "-avd", name, "-port", "5554", "-no-window", "-no-audio",
                                    "-no-snapshot", "-no-boot-anim", "-wipe-data", "-gpu", "swiftshader_indirect",
                                    "-memory", memory, "-cores", cores, "-partition-size", "8192"], stdout=log,
                                   stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 240
            while process.poll() is None and time.monotonic() < deadline:
                ready = adb("shell", "getprop", "sys.boot_completed").stdout.strip() == "1"
                if ready and adb("shell", "cmd", "package", "path", "android").stdout.startswith("package:"):
                    print("AVD_READY", *(adb("shell", "getprop", prop).stdout.strip() or "unset" for prop in
                                        ("ro.build.version.sdk", "ro.product.cpu.abilist", "ro.dalvik.vm.native.bridge")))
                    yield
                    return
                time.sleep(4)
            raise DiagnosticError(f"AVD did not reach Package Manager readiness, emulator exit={process.poll()}")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)


def foreground():
    state = adb("shell", "dumpsys", "activity", "activities")
    return (adb("shell", "pidof", PACKAGE).returncode == 0 and
            any(PACKAGE + "/" in line and ("mResumedActivity" in line or "topResumedActivity" in line)
                for line in state.stdout.splitlines()))


def check_screen():
    path = "/data/local/tmp/mqga-diagnostic-window.xml"
    try:
        if adb("shell", "uiautomator", "dump", path, timeout=25).returncode != 0:
            return False
        tree = ET.fromstring(adb("exec-out", "cat", path).stdout)
        markers = re.compile(r"登录|用户协议|隐私|手机号|QQ号|sign in|log in|privacy|terms", re.I)
        return any(node.get("package") == PACKAGE and any(markers.search(node.get(key, ""))
                   for key in ("text", "content-desc")) for node in tree.iter("node"))
    except ET.ParseError:
        return False
    finally:
        adb("shell", "rm", "-f", path)


def observe(label, apk):
    installed = adb("install", "--no-streaming", str(apk), timeout=150)
    if installed.returncode or "Success" not in installed.stdout:
        token = re.search(r"INSTALL_(?:FAILED|PARSE_FAILED)_[A-Z0-9_]+", installed.stdout)
        reason = token.group(0) if token else "UNCLASSIFIED_INSTALL_FAILURE"
        print(f"{label} INSTALL_FAILED {reason}")
        if label == "official" and reason == "INSTALL_FAILED_NO_MATCHING_ABIS":
            raise EnvironmentUnavailable(reason)
        raise DiagnosticError(f"{label} could not be installed")
    print(f"{label} INSTALL_OK")
    launcher = adb("shell", "cmd", "package", "resolve-activity", "--brief", "-a", "android.intent.action.MAIN",
                   "-c", "android.intent.category.LAUNCHER", PACKAGE).stdout.strip().splitlines()
    if not launcher or not launcher[-1].startswith(PACKAGE + "/"):
        raise DiagnosticError(f"{label} launcher resolution failed")

    def start(phase, seconds):
        result = adb("shell", "am", "start", "-W", "-n", launcher[-1], timeout=45)
        status = re.search(r"^Status:\s*(ok|timeout)\s*$", result.stdout, re.M | re.I)
        detected_error = re.search(r"SecurityException|Permission Denial|ActivityNotFoundException|Error type [0-9]+|"
                                   r"unable to resolve Intent|Activity not started|Error: Activity class",
                                   result.stdout, re.I)
        status_label = status.group(1).lower() if status else "unreported"
        error_label = detected_error.group(0) if detected_error else "none"
        wait = re.search(r"^WaitTime:\s*(\d+)", result.stdout, re.M)
        print(f"{label} {phase} LAUNCH_RESULT adb_exit={result.returncode} status={status_label} "
              f"wait_ms={wait.group(1) if wait else 'unreported'} error={error_label}")
        if result.returncode or status_label != "ok":
            current = foreground()
            print(f"{label} {phase} post_launch_foreground={current}")
            if os.environ.get("DIAGNOSTIC_TRACE_ONLY") == "true" and status_label == "timeout" and current:
                for _ in range(seconds // 5):
                    time.sleep(5)
                    if not foreground():
                        print(f"{label} {phase} POST_TIMEOUT_PROCESS_LOST")
                        break
                else:
                    print(f"{label} {phase} POST_TIMEOUT_UI_OBSERVED {check_screen()}")
            raise DiagnosticError(f"{label} {phase} launcher start failed")
        for _ in range(seconds // 5):
            time.sleep(5)
            if not foreground():
                raise DiagnosticError(f"{label} {phase} lost the foreground or process")
        if not check_screen():
            raise DiagnosticError(f"{label} {phase} consent or login UI not confirmed")
        print(f"{label} {phase} STARTUP_UI_VERIFIED {seconds}s")

    try:
        start("cold", 30)
        if adb("shell", "input", "keyevent", "KEYCODE_HOME").returncode:
            raise DiagnosticError(f"{label} could not switch to the background")
        start("resume", 10)
        if adb("shell", "am", "force-stop", PACKAGE).returncode:
            raise DiagnosticError(f"{label} could not stop before second launch")
        start("restart", 15)
    finally:
        exits = adb("shell", "dumpsys", "activity", "exit-info", PACKAGE)
        reasons = set(re.findall(r"reason=\d+\s*\(([A-Z_]+)\)", exits.stdout))
        print(f"{label} EXIT_REASONS {','.join(sorted(reasons)) or 'none'}")
        target = re.escape(PACKAGE) + r"(?::[A-Za-z0-9_.$-]+)?"
        signals = re.findall(r"process=(" + target + r")\b[^\n]*reason=\d+\s*\(SIGNALED\)[^\n]*\bstatus=(\d+)",
                             exits.stdout)
        for process, signal in sorted(set(signals)):
            print(f"{label} SIGNALED process={process} status={signal}")
        crashes = reasons & {"CRASH", "CRASH_NATIVE", "ANR"}
        crash_buffer = adb("logcat", "-b", "crash", "-d").stdout
        target_lines = bool(re.search(r"(?:Process: |Cmdline: )" + re.escape(PACKAGE) + r"(?:[,:\s]|$)", crash_buffer))
        if crashes or target_lines:
            print(f"{label} CRASH_EVIDENCE exit_reasons={','.join(sorted(crashes)) or 'none'} "
                  f"target_in_crash_buffer={target_lines} "
                  f"native_link_error={target_lines and 'UnsatisfiedLinkError' in crash_buffer}")
            for block in re.split(r"(?=FATAL EXCEPTION:)", crash_buffer):
                process = re.search(r"Process: (" + target + r"),", block)
                if process is None or "FATAL EXCEPTION:" not in block:
                    continue
                exceptions = re.findall(r"(?:Caused by:\s+|AndroidRuntime:\s+)"
                                        r"((?:java|android|kotlin)\.[A-Za-z0-9_.$]+(?:Error|Exception))(?=[:\s]|$)", block)
                frames = re.findall(r"\bat (io\.github\.qauxv\.[A-Za-z0-9_.$]+)\(", block)
                print(f"{label} JAVA_CRASH process={process.group(1)} exceptions={','.join(exceptions) or 'unreported'} "
                      f"qauxiliary_frames={','.join(frames[:6]) or 'none'}")
            if "ANR" in crashes:
                last = adb("shell", "dumpsys", "activity", "lastanr").stdout
                processes = sorted(set(re.findall(r"process=(" + target + r")\b[^\n]*reason=\d+\s*\(ANR\)",
                                                   exits.stdout)))
                reason = re.search(r"Reason:\s*([^\n]+)", last, re.I)
                events = adb("logcat", "-b", "events", "-d", "-s", "am_anr:I").stdout
                kind = "unclassified"
                details = [reason.group(1)] if reason else []
                details.extend(line for line in events.splitlines() if PACKAGE in line)
                for phrase in ("input dispatching timed out", "executing service", "broadcast", "content provider"):
                    if any(phrase in detail.lower() for detail in details):
                        kind = phrase
                        break
                memory = adb("shell", "cat", "/proc/meminfo").stdout
                memory_summary = " ".join(re.findall(r"^(?:MemTotal|MemAvailable):\s+\d+\s+kB$", memory, re.M))
                print(f"{label} ANR_SUMMARY processes={','.join(processes) or 'unreported'} kind={kind} {memory_summary}")
            raise DiagnosticError(f"{label} startup generated a crash or ANR")


def smoke(directory):
    build_meta = f"image_runner={os.environ.get('ImageVersion', 'unknown')} commit={os.environ.get('GITHUB_SHA', 'local')}"
    print(build_meta)
    requested_cores = int(os.environ.get("MQGA_AVD_CORES", "2"))
    host_cores = len(os.sched_getaffinity(0))
    if requested_cores > host_cores:
        raise DiagnosticError(f"Runner exposes {host_cores} CPUs, expected at least {requested_cores}")
    print(f"AVD_RESOURCES host_cores={host_cores} guest_cores={requested_cores} "
          f"guest_memory_mib={os.environ.get('MQGA_AVD_MEMORY_MIB', '3072')}")
    sdk = Path(os.environ["ANDROID_HOME"])
    binary = sdk / "emulator" / "emulator"
    if not os.access(binary, os.X_OK):
        raise DiagnosticError("Android SDK emulator binary is unavailable")
    if not os.access("/dev/kvm", os.R_OK | os.W_OK) or run(binary, "-accel-check").returncode:
        raise EnvironmentUnavailable("KVM access or emulator acceleration unavailable")
    print("KVM_ACCELERATION_AVAILABLE")
    original = directory / "QQ-9.5.0.apk"
    candidate, = directory.glob("*-lspatched.apk")
    os.environ["ANDROID_AVD_HOME"] = str(directory / "avd")
    Path(os.environ["ANDROID_AVD_HOME"]).mkdir(exist_ok=True)
    for index, image in enumerate(IMAGES):
        properties = sdk.joinpath(*image.split(";")) / "source.properties"
        if run("sdkmanager", "--install", image, timeout=420).returncode or not properties.is_file():
            raise DiagnosticError(f"Failed to install or identify emulator image {image}")
        revision = next((line for line in properties.read_text().splitlines() if line.startswith("Pkg.Revision")), None)
        print(f"AVD_IMAGE {image} {revision or 'revision not recorded'}")
        name = f"mqga-diagnostic-{index}"
        if run("avdmanager", "create", "avd", "--name", name, "--package", image, "--force",
               input_text="no\n", timeout=60).returncode:
            raise DiagnosticError(f"AVD creation failed for {image}")
        if os.environ.get("DIAGNOSTIC_TRACE_ONLY") == "true":
            with emulator(binary, directory, name):
                observe("diagnostic", candidate)
            print("DIAGNOSTIC_TRACE_NO_ANR")
            return
        try:
            with emulator(binary, directory, name):
                observe("official", original)
        except EnvironmentUnavailable:
            if index + 1 < len(IMAGES):
                continue
            raise
        with emulator(binary, directory, name):
            observe("diagnostic", candidate)
        print("DIAGNOSTIC_STARTUP_VERIFIED account=unused signature_bypass=disabled")
        return


if __name__ == "__main__":
    destination = Path(os.environ["RUNNER_TEMP"]) / "mqga-modern-diagnostic"
    destination.mkdir(exist_ok=True)
    try:
        {"build": build, "smoke": smoke}[sys.argv[1]](destination)
    except EnvironmentUnavailable as error:
        raise SystemExit(f"ENV_UNAVAILABLE {error}") from None
    except (DiagnosticError, ci.BuildError, presets.PresetError, subprocess.TimeoutExpired) as error:
        raise SystemExit(f"DIAGNOSTIC_FAILED {error}") from None
