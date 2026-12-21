#!/usr/bin/env python3
"""No device-specific code (U10; discovery proposal sec. 13.3): devd and the
bridges must work for any class-compliant USB audio device, so their code
may not know a vendor, a product or a model. Comments and docstrings may
mention devices (history, examples); code may not: no string, name or
number of the code itself, and no comparison against a vendor or product.

Also: devd_scan's list of sample formats is exactly what the bridges convert
(bridge_core.c fmt_ok).

    python -m unittest test_devd_generic
"""

import ast
import json
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import devd_scan                                     # noqa: E402

TOOLS = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(TOOLS)
APPS = os.path.join(REPO, "yocto", "meta-fpgamixer", "recipes-apps")

# The code that handles connected devices. Each new part of D1 is added here.
PYTHON = ["devd.py", "devd_scan.py", "devd_pool.py", "mixer_devices.py"]
C = [os.path.join("fpgamixer-bridge-core", f) for f in
     ("bridge_core.c", "bridge_core.h", "bridge_convert.h", "bridge_rate_src.c", "bridge_rate_poly.c")] + \
    [os.path.join("fpgamixer-usbhost", "files", "fpgamixer-usbhost-bridge.c")]
# ... and their configuration and units: no device named in them either.
CONFIG = [os.path.join("fpgamixer-usbhost", "files", f) for f in ("usbhost.conf", "fpgamixer-usbhost-bridge@.service")] + \
    [os.path.join("fpgamixer-devd", "files", "fpgamixer-devd.service")]

# Makers and models of USB audio gear: none may appear in the code.
MAKERS = ("Focusrite", "Scarlett", "MOTU", "Behringer", "PreSonus", "Roland", "Yamaha", "Steinberg",
          "RME", "Universal Audio", "Apollo", "Zoom", "Tascam", "Native Instruments", "Komplete",
          "Audient", "Solid State Logic", "Apogee", "Arturia", "M-Audio", "Line 6", "Antelope",
          "Allen & Heath", "Midas", "Mackie", "Soundcraft", "Rode", "Shure", "Elgato", "Avid")


# A comparison with a fixed value that involves one of these picks out a device.
IDENTITY = re.compile(r"\b(vendor|product|idVendor|idProduct|card_id|serial)\b|\.name\b")


def seen_devices():
    """The vendor and product ids and the names of the real devices in the
    test captures: none may appear in the code either."""
    ids, names = set(), set()
    for f in os.listdir(os.path.join(TOOLS, "testdata")):
        if f.startswith("devd_") and f.endswith(".json"):
            with open(os.path.join(TOOLS, "testdata", f)) as fh:
                fx = json.load(fh)
            for path, v in fx["text"].items():
                key = path.rsplit("/", 1)[-1]
                if key in ("idVendor", "idProduct"):
                    ids.add(v.lower())
                elif key in ("product", "manufacturer"):
                    names.add(v)
    return ids, names


def code_of_python(path):
    """(strings, names, numbers, comparisons) of a module's code: every string
    constant except docstrings, every identifier, every int constant, and
    the source of each comparison with a fixed (non-empty) value."""
    with open(path, encoding="utf-8") as f:
        src = f.read()
    tree = ast.parse(src)
    docs = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant):
                docs.add(id(node.body[0].value))
    strings, names, numbers, compares = [], [], [], []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and id(node) not in docs:
            if isinstance(node.value, str):
                strings.append(node.value)
            elif isinstance(node.value, int) and not isinstance(node.value, bool):
                numbers.append(node.value)
        elif isinstance(node, ast.Name):
            names.append(node.id)
        elif isinstance(node, ast.Attribute):
            names.append(node.attr)
        elif isinstance(node, ast.Compare):
            sides = [node.left] + node.comparators
            fixed = [x for x in sides if isinstance(x, ast.Constant) and isinstance(x.value, (str, int))
                     and not isinstance(x.value, bool) and x.value not in ("", 0)]
            if fixed:                  # only a comparison with a fixed value can pick out a device
                compares.append(ast.get_source_segment(src, node) or "")
    return strings, names, numbers, compares


def code_of_c(path):
    """A C file without its comments."""
    with open(path, encoding="utf-8") as f:
        return code_of_c_text(f.read())


def maker_hits(text):
    return [m for m in MAKERS if re.search(rf"(?<![A-Za-z]){re.escape(m)}(?![A-Za-z])", text, re.I)]


class NoDeviceSpecificCode(unittest.TestCase):

    def setUp(self):
        self.ids, self.names = seen_devices()
        self.assertTrue(self.ids and self.names, "the test captures are missing")

    def test_python(self):
        for f in PYTHON:
            strings, names, numbers, compares = code_of_python(os.path.join(TOOLS, f))
            text = "\n".join(strings + names)
            self.assertEqual(maker_hits(text), [], f)
            for s in strings:
                self.assertNotIn(s.lower(), self.ids, f"{f}: {s!r}")
                self.assertNotIn(s, self.names, f"{f}: {s!r}")
            for n in numbers:      # small ids (the M2's product is 0x000b) are ordinary numbers too
                if n >= 0x100:
                    self.assertNotIn(f"{n:04x}", self.ids, f"{f}: {n:#06x}")
            for c in compares:
                self.assertIsNone(IDENTITY.search(c), f"{f}: compares a device's identity: {c}")

    def test_c(self):
        for f in C:
            code = code_of_c(os.path.join(APPS, f))
            self.assertEqual(maker_hits(code), [], f)
            self.assertIsNone(re.search(r"idVendor|idProduct|\bVID\b|\bPID\b", code), f)
            for i in self.ids:
                self.assertIsNone(re.search(rf"0x{i}\b|\"{i}\"", code, re.I), f"{f}: {i}")
            for n in self.names:
                self.assertNotIn(f'"{n}"', code, f)

    def test_config_and_units(self):
        for f in CONFIG:
            with open(os.path.join(APPS, f), encoding="utf-8") as fh:
                text = "\n".join(l for l in fh.read().splitlines() if not l.lstrip().startswith("#"))
            self.assertEqual(maker_hits(text), [], f)
            for n in self.names:
                self.assertIsNone(re.search(rf"(?<![A-Za-z0-9]){re.escape(n)}(?![A-Za-z0-9])", text), f"{f}: {n}")

    def test_the_check_finds_what_it_looks_for(self):
        """The check itself: device-specific code is caught, comments aren't."""
        sample = os.path.join(TOOLS, "testdata", "_generic_check_sample.py")
        try:
            with open(sample, "w") as fh:
                fh.write('"""Written for the Focusrite and the M2."""\n'
                         '# a MOTU comment\n'
                         'def f(card):\n'
                         '    if card.vendor == "1235":\n'
                         '        return "Scarlett"\n'
                         '    return card.name == "M2"\n')
            strings, names, numbers, compares = code_of_python(sample)
        finally:
            os.remove(sample)
        self.assertEqual(maker_hits("\n".join(strings + names)), ["Scarlett"])
        self.assertIn("1235", strings)
        self.assertIn("M2", strings)
        self.assertEqual([c for c in compares if IDENTITY.search(c)],
                         ['card.vendor == "1235"', 'card.name == "M2"'])
        self.assertEqual(maker_hits(code_of_c_text('/* MOTU */ int x; // Focusrite\nchar *s = "Zoom";')), ["Zoom"])


def code_of_c_text(src):
    src = re.sub(r"/\*.*?\*/", " ", src, flags=re.S)
    return re.sub(r"//[^\n]*", " ", src)


class FormatsMatchTheBridge(unittest.TestCase):

    def test_bridge_formats_are_fmt_ok(self):
        with open(os.path.join(APPS, "fpgamixer-bridge-core", "bridge_core.c"), encoding="utf-8") as f:
            src = f.read()
        body = re.search(r"static int fmt_ok\(snd_pcm_format_t f\)\s*\{(.*?)\}", src, re.S).group(1)
        self.assertEqual(set(re.findall(r"SND_PCM_FORMAT_(\w+)", body)), set(devd_scan.BRIDGE_FORMATS))
        for fmt in devd_scan.BRIDGE_FORMATS:          # each one unpacked and packed, not just accepted
            self.assertGreaterEqual(src.count(f"case SND_PCM_FORMAT_{fmt}:"), 2 if fmt != "S24_LE" else 0, fmt)


if __name__ == "__main__":
    unittest.main()
