"""Frozen upstream Classic inputs for the private startup comparison."""

from concurrent.futures import ThreadPoolExecutor
import os

import ci_modules as ci


# Source asset ID, source digest, module APK digest, module certificate digest.
INPUTS = {
    "QAuxiliary": (15456263104, "57c94a1d6e72b27a728665ea0684ca809d782b66c65e2613f05e9ebd1dbcc759",
                   "9a4bf68164cb4fee89800f60bee7f50e068652b215170d3b7789f154708e7f7b",
                   "c35fe6aa95ce531c216fc65c24cac7215019e590b314fbec07d17c9300d71500"),
    "QFun": (803662854, "9887c1d5a0472d18c29ecc35cbcc969c87f223c0a45a7f90edb0c7aee4f73c72",
             "9887c1d5a0472d18c29ecc35cbcc969c87f223c0a45a7f90edb0c7aee4f73c72",
             "0e1b6dba770561f05e6db913fc65945117fd4dfe3a9e1d048fd40e3cd568cafe"),
    "QWish": (911185146, "7d7efc5786a0eba5ad3871ce4605c921c45ab0779422dcf250536420a49c0bfd",
              "7d7efc5786a0eba5ad3871ce4605c921c45ab0779422dcf250536420a49c0bfd",
              "64f664c7997dfd3ad6424408c5a544e5954acb5281c50249d5f6061fb4ee123f"),
    "XAutoDaily": (465545738, "ba91ec13f71beba82fd518aa60339a11eb5265445ea611edb9d9676799b5f7d0",
                   "ba91ec13f71beba82fd518aa60339a11eb5265445ea611edb9d9676799b5f7d0",
                   "de2ace9278205d668d72fdfb8b3eb71c29d7132593e08da2e5982dbaf84d8908"),
    "TSBattery": (16845805592, "ba65a2216a410a39fa93072ca989b8da4c95f292a35b607d47a11e18dd95df0e",
                  "06e0b7fabdcfed7ad1ac11eeaf98c7a2b46723c4e344974a6b74b1bc5123dd84",
                  "1f3a4525bfc903048f9dc4c15c602b427d1b7f4c080341a6297892e499569f27"),
    "ImPad": (16573830501, "a565e66f62edfd5e0419d316da11d248f22a60860ee58551d1b64a2da0ca60d2",
              "6c672dce50a911c65934e65a613364854eee85fdfe0091234f9050c0432e1dd9",
              "d1e2f14a6851822874a6753041ea5681f91ad33e7ec0d9fd264d52f174b8b409"),
}

PREVIOUS_QWISH = (901111350, "f85ee390da2729b0c4458f528836b8866651775baec2ec67f7ede1b5e3701aba",
                  "f85ee390da2729b0c4458f528836b8866651775baec2ec67f7ede1b5e3701aba",
                  "64f664c7997dfd3ad6424408c5a544e5954acb5281c50249d5f6061fb4ee123f")


def fetch_modules(directory):
    selection = os.environ.get("DIAGNOSTIC_MODULES")
    names = selection.split(",") if selection else list(INPUTS)
    if len(names) != len(set(names)) or any(name not in INPUTS for name in names):
        raise ci.BuildError("Invalid diagnostic module selection")
    print(f"CLASSIC_TEST_MODULES {','.join(names)}")

    def fetch(name):
        spec = ci.MODULES[name]
        previous_qwish = name == "QWish" and os.environ.get("DIAGNOSTIC_QWISH_BASELINE") == "3.1.3"
        locked_id, archive_digest, apk_digest, certificate = PREVIOUS_QWISH if previous_qwish else INPUTS[name]
        try:
            if previous_qwish:
                source = ci.resolve_release(spec["repo"], spec["asset_pattern"],
                                            api=lambda _: ci.github_api(f"repos/{spec['repo']}/releases/tags/313-3.1.3"))
                print("QWish comparison uses the locked official 3.1.3 release")
            else:
                source = ci.resolve_module(name, spec)
        except ci.BuildError as error:
            raise ci.BuildError(f"{name}: official input resolution failed ({type(error).__name__})") from None
        actual_id = source.get("artifact_id", source.get("asset_id"))
        if (actual_id, source.get("digest")) != (locked_id, "sha256:" + archive_digest):
            raise ci.BuildError(f"{name}: resolved source differs from the previously verified input")
        path = directory / f"{name}.apk"
        if source["kind"] == "upstream-ci":
            ci.fetch_ci_artifact(name, source, path)
        else:
            ci.download(source["url"], path, name, source["digest"], source["asset_size"], validate=ci.validate_apk)
        if ci.sha256(path) != apk_digest:
            raise ci.BuildError(f"{name}: module APK differs from the previously verified input")
        return path, apk_digest, certificate, spec["package"]

    with ThreadPoolExecutor(max_workers=3) as pool:
        return list(pool.map(fetch, names))
