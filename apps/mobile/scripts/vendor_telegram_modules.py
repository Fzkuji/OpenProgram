#!/usr/bin/env python3
"""Copy Telegram iOS modules into TelegramKit by Telegram's own build files.

    vendor_telegram_modules.py <Telegram-iOS checkout> [--report]

Telegram describes every module in a Bazel BUILD file: its sources and the
modules it depends on. This reads those files, takes the modules named in
ios/TelegramKit/Modules.roots with everything they depend on, copies their
sources unchanged into ios/TelegramKit/Sources/<module>/ and writes
ios/TelegramKit/Modules.json, which Package.swift turns into targets.

A module Package.swift declares itself is left alone and ends the walk: the
hand-laid modules of vendor-telegram-ui.sh.

Modules.roots also names the stand-ins, one per line as `!Module`: modules
that bind a native library this app does not build (Telegram's media
codecs, its calls, its wallet). A stand-in keeps Telegram's public headers,
copied unchanged into ios/TelegramKit/Standins/<module>/, so everything
above it compiles as it is; beside them goes Stubs.m, written here from
those headers: every class, function and constant they declare, doing
nothing. `!Module: A B` gives the modules its headers import. A stand-in
for a Swift module is written by hand under ios/TelegramKit/Shims/<module>/,
which is used whenever it exists: such a module has no headers of its own,
or only the one Swift generated for Objective-C, which does not carry the
names Swift code calls it by.

A module that is headers alone (boost's regex) gets one file of this
script's beside them, HeadersOnly.c, which holds nothing: Xcode links an
object file for every target of a package, and makes none without a source.

A module's BUILD file can also name resource bundles (`data`, an
apple_resource_bundle): Metal shaders mostly, which its code loads from a
bundle of that name in the app. Their files are copied unchanged into
ios/TelegramKit/Bundles/<bundle>/, and scripts/build-telegram-bundles.sh,
a build phase of the app, makes each bundle from them as Telegram's build
does (the shaders compiled into its default.metallib).

`-Module` leaves a module out altogether, and `-Module: path` one of its
files: the parts of Telegram's app that exist for its own app target (its
app delegate, its extensions). `+Module: path` copies a folder of
resources beside a module's sources, where Telegram's build packs one into
a resource bundle of its own. `=Module: flags` gives a module linker flags
its BUILD file does not: what Telegram's link gets from a library this app
stands in for, or from linking archives where Xcode links one object file
for each target of a package.

Telegram's build takes a configuration (build-system/
template_minimal_development_configuration.json names its keys): the API
id and hash a developer registers with Telegram, and the kind of build.
This app never signs in to Telegram, so it has neither: BUILD_CONFIGURATION
below.

--report prints the modules the roots reach and the dependencies nothing
provides, and copies nothing.
"""
from __future__ import annotations

import glob as globbing
import filecmp
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

SOURCE_SUFFIXES = (".swift", ".m", ".mm", ".c", ".cpp", ".cc", ".h", ".hpp", ".inc")

# @build_configuration//:variables.bzl, which Telegram's build writes from
# the developer's configuration file.
BUILD_CONFIGURATION = {
    "telegram_api_id": "0",
    "telegram_api_hash": "",
    "telegram_is_internal_build": "false",
    "telegram_is_appstore_build": "true",
    "telegram_appstore_id": "0",
    "telegram_app_specific_url_scheme": "openprogram",
    "telegram_enable_icloud": False,
    "telegram_enable_siri": False,
    "telegram_enable_watch": False,
    "telegram_use_xcode_managed_codesigning": False,
    "telegram_premium_iap_product_id": "",
}


class Library:
    def __init__(self, kind: str, package: str, directory: str, attrs: dict):
        self.kind = kind
        self.package = package
        self.directory = directory
        self.name = attrs["name"]
        self.module = attrs.get("module_name") or self.name
        self.attrs = attrs


class Select:
    """select({...}): the default branch, or every branch's values."""

    def __init__(self, branches: dict):
        value = branches.get("//conditions:default")
        if value is None:
            value = []
            for part in branches.values():
                if isinstance(part, list):
                    value = value + part
        self.value = value if isinstance(value, list) else []

    def __add__(self, other):
        return self.value + (other.value if isinstance(other, Select) else list(other))

    def __radd__(self, other):
        return list(other) + self.value


class Anything:
    """Any other rule, macro or value of a BUILD file: nothing this copies."""

    def __call__(self, *args, **kwargs):
        return self

    def __getattr__(self, name):
        return self

    def __iter__(self):
        return iter(())

    def __add__(self, other):
        return other

    def __radd__(self, other):
        return other

    def __getitem__(self, key):
        return self

    def __bool__(self):
        return False

    def __str__(self):
        return ""

    def __format__(self, spec):
        return ""

    def format(self, *args, **kwargs):
        return ""


def read_builds(checkout: str) -> dict[str, Library]:
    libraries: dict[str, Library] = {}
    for top in ("submodules", "third-party", "Telegram"):
        for base, dirs, files in os.walk(os.path.join(checkout, top)):
            dirs[:] = [d for d in dirs if d not in (".swiftpm-work", "SwiftPMGenerated", ".build")]
            if "BUILD" not in files:
                continue
            package = os.path.relpath(base, checkout)

            def glob(include, exclude=(), allow_empty=True, exclude_directories=1, _base=base):
                found: list[str] = []
                for pattern in include:
                    found += globbing.glob(os.path.join(_base, pattern), recursive=True)
                dropped: set[str] = set()
                for pattern in exclude:
                    dropped.update(globbing.glob(os.path.join(_base, pattern), recursive=True))
                return sorted({os.path.relpath(f, _base) for f in found if f not in dropped and os.path.isfile(f)})

            def rule(kind, _package=package, _base=base):
                def call(**attrs):
                    if isinstance(attrs.get("name"), str):
                        libraries[f"//{_package}:{attrs['name']}"] = Library(kind, _package, _base, attrs)
                return call

            def prebuilt_framework(_package=package, _base=base, **attrs):
                # A framework Telegram links prebuilt: its headers, for a stand-in.
                name = attrs.get("name")
                pattern = os.path.join(_base, f"{name}.xcframework", "ios-arm64_x86_64-simulator", "*.framework", "Headers", "**", "*.h")
                headers = sorted(os.path.relpath(f, _base) for f in globbing.glob(pattern, recursive=True))
                if headers:
                    folder = os.path.commonpath([os.path.dirname(h) for h in headers])
                    libraries[f"//{_package}:{name}"] = Library("objc", _package, _base, {"name": name, "hdrs": headers, "includes": [folder]})

            def intent_library(_package=package, _base=base, **attrs):
                # The classes of an intent definition, which Telegram's build
                # has Xcode's intentbuilderc write.
                name = attrs.get("name")
                folder = os.path.join(_base, f"{name}.generated")
                if not os.path.isdir(folder):
                    os.makedirs(folder)
                    subprocess.run(["xcrun", "intentbuilderc", "generate", "-input", os.path.join(_base, attrs["src"]), "-output", folder,
                                    "-classPrefix", "", "-language", "Swift", "-swiftVersion", "5", "-visibility", "public"], check=True, capture_output=True)
                sources = sorted(os.path.relpath(f, _base) for f in globbing.glob(os.path.join(folder, "*.swift")))
                libraries[f"//{_package}:{name}"] = Library("swift", _package, _base, {"name": name, "module_name": attrs.get("module_name"), "srcs": sources})

            other = Anything()

            class Scope(dict):
                def __missing__(self, key):
                    return other

            scope = Scope(BUILD_CONFIGURATION)
            scope.update({
                "glob": glob,
                "package_name": lambda _package=package: _package,
                # build-system/bazel-utils/unique_directories.bzl
                "unique_directories": lambda paths: list(dict.fromkeys(os.path.dirname(p) for p in paths if "/" in p)),
                "select": lambda branches, **_: Select(branches),
                "swift_library": rule("swift"),
                "apple_resource_bundle": rule("bundle"),
                "filegroup": rule("filegroup"),
                "objc_library": rule("objc"),
                "cc_library": rule("cc"),
                "apple_static_xcframework_import": prebuilt_framework,
                "swift_intent_library": intent_library,
                "True": True,
                "False": False,
                "None": None,
            })
            text = open(os.path.join(base, "BUILD"), errors="replace").read()
            try:
                exec(compile(text, os.path.join(base, "BUILD"), "exec"), scope)
            except Exception as error:  # reported, not fatal: its modules are then simply not found
                print(f"note: {package}/BUILD not read ({type(error).__name__}: {error})", file=sys.stderr)
    return libraries


def resolve(label: str, package: str) -> str:
    if label.startswith(":"):
        return f"//{package}{label}"
    if label.startswith("@"):
        return label
    if ":" not in label:
        return f"{label}:{label.rsplit('/', 1)[-1]}"
    return label


def as_list(value) -> list:
    if isinstance(value, Select):
        return value.value
    if isinstance(value, Anything):
        return []
    return [v for v in (value or []) if isinstance(v, str)]


def declared_targets(manifest: str) -> set[str]:
    text = open(manifest).read()
    return set(re.findall(r'\.(?:target|binaryTarget)\(\s*name:\s*"([^"]+)"', text))


# --- Stand-ins: Stubs.m from a module's public headers ---------------------

def sdk_path() -> str:
    return subprocess.run(["xcrun", "--sdk", "iphonesimulator", "--show-sdk-path"], capture_output=True, text=True, check=True).stdout.strip()


def is_struct(type_info: dict) -> bool:
    text = type_info.get("desugaredQualType") or type_info.get("qualType", "")
    text = text.replace("const ", "").strip()
    return (text.startswith("struct ") or text.startswith("union ")) and not text.endswith("*")


def body_for(type_info: dict, init: bool = False) -> str:
    text = type_info.get("qualType", "void").strip()
    if text == "void":
        return "{}"
    if init:
        return "{ return [super init]; }"
    if is_struct(type_info):
        return "{ %s value; memset(&value, 0, sizeof(value)); return value; }" % text
    return "{ return 0; }"


def function_return(qual: str) -> str:
    """The return type of a function type printed as `RET (PARAMS)`."""
    depth = 0
    for index in range(len(qual) - 1, -1, -1):
        if qual[index] == ")":
            depth += 1
        elif qual[index] == "(":
            depth -= 1
            if depth == 0:
                return qual[:index].strip()
    return qual


def declare(type_text: str, name: str) -> str:
    """`type name`, with the name inside a block or function pointer type."""
    for marker in ("(^", "(*"):
        at = type_text.find(marker)
        if at >= 0:
            end = at + len(marker)
            # nullability qualifiers sit between the marker and the `)`
            close = type_text.find(")", end)
            return type_text[:close] + " " + name + type_text[close:]
    return f"{type_text} {name}"


def write_stubs(directory: str, include_root: str, headers: list[str], extra_includes: list[str]) -> None:
    """Stubs.m beside a stand-in's headers: what they declare, doing nothing."""
    root = os.path.join(directory, include_root) if include_root else directory
    imports = [os.path.relpath(os.path.join(directory, h), root) for h in headers if h.endswith(".h")]
    umbrella = "".join(f'#import "{h}"\n' for h in imports)
    with tempfile.TemporaryDirectory() as temp:
        probe = os.path.join(temp, "umbrella.m")
        open(probe, "w").write(umbrella)
        command = [
            "xcrun", "--sdk", "iphonesimulator", "clang", "-x", "objective-c", "-fsyntax-only", "-fobjc-arc", "-fmodules",
            "-target", "arm64-apple-ios17.0-simulator", "-isysroot", sdk_path(), "-I", root, "-w",
        ]
        for include in extra_includes:
            command += ["-I", include]
        command += ["-Xclang", "-ast-dump=json", probe]
        result = subprocess.run(command, capture_output=True, text=True)
        if not result.stdout.strip():
            sys.exit(f"clang could not read the headers of {directory}:\n{result.stderr[:2000]}")
        tree = json.loads(result.stdout)

    real_root = os.path.realpath(root)
    current = {"file": ""}

    def see(location: dict | None) -> None:
        if not location:
            return
        for key in ("spellingLoc", "expansionLoc"):
            if key in location:
                see(location[key])
        if "file" in location:
            current["file"] = os.path.realpath(location["file"])

    def walk_locations(node: dict) -> None:
        see(node.get("loc"))
        span = node.get("range") or {}
        see(span.get("begin"))
        see(span.get("end"))

    def drain(node: dict) -> None:
        """Keep `current` in step with the dump's order through a subtree."""
        for child in node.get("inner", []) or []:
            walk_locations(child)
            drain(child)

    out: list[str] = ["// Written by apps/mobile/scripts/vendor_telegram_modules.py from the headers", "// beside it: what they declare, doing nothing.", "#import <Foundation/Foundation.h>", "#import <string.h>"]
    out += [f'#import "{h}"' for h in imports]
    out.append("")
    out.append("#pragma clang diagnostic ignored \"-Wincomplete-implementation\"")
    out.append("#pragma clang diagnostic ignored \"-Wobjc-property-implementation\"")
    out.append("#pragma clang diagnostic ignored \"-Wobjc-designated-initializers\"")
    out.append("#pragma clang diagnostic ignored \"-Wnonnull\"")
    out.append("#pragma clang diagnostic ignored \"-Wobjc-protocol-method-implementation\"")
    out.append("")
    implemented: set[str] = set()

    def method_text(method: dict) -> str | None:
        selector = method.get("name", "")
        parts = selector.split(":")
        params = [c for c in method.get("inner", []) or [] if c.get("kind") == "ParmVarDecl"]
        sign = "-" if method.get("instance", True) else "+"
        result = method.get("returnType", {"qualType": "void"})
        head = f"{sign} ({result.get('qualType', 'void')})"
        if params:
            pieces = []
            for index, param in enumerate(params):
                label = parts[index] if index < len(parts) else ""
                pieces.append(f"{label}:({param.get('type', {}).get('qualType', 'id')})a{index}")
            head += " ".join(pieces)
            if method.get("variadic"):
                head += ", ..."
        else:
            head += selector
        init = bool(method.get("instance", True)) and selector.startswith("init") and result.get("qualType", "").split(" ")[0] in ("instancetype", "id")
        return f"{head} {body_for(result, init)}"

    def container(node: dict, title: str) -> None:
        lines = []
        seen: set[tuple[bool, str]] = set()
        for child in node.get("inner", []) or []:
            walk_locations(child)
            kind = child.get("kind")
            if kind == "ObjCMethodDecl":
                key = (bool(child.get("instance", True)), child.get("name", ""))
                implicit = child.get("isImplicit")
                # An instance property of a class is synthesised; a class
                # property and a category's are not.
                if implicit and node.get("kind") == "ObjCInterfaceDecl" and key[0]:
                    drain(child)
                    continue
                if key not in seen:
                    seen.add(key)
                    lines.append(method_text(child))
            drain(child)
        out.append(f"@implementation {title}")
        out.extend(line for line in lines if line)
        out.append("@end")
        out.append("")

    # A class named before its interface (`@class X;`) is dumped there too,
    # with its superclass and nothing in it: its stubs are written from the
    # interface, where its methods are.
    declared = {n.get("name", "") for n in tree.get("inner", []) or [] if n.get("kind") == "ObjCInterfaceDecl" and n.get("inner")}

    for node in tree.get("inner", []) or []:
        walk_locations(node)
        mine = current["file"].startswith(real_root + os.sep)
        kind = node.get("kind")
        if not mine or node.get("isImplicit"):
            drain(node)
            continue
        if kind == "ObjCInterfaceDecl" and (node.get("inner") or ("super" in node and node.get("name", "") not in declared)):
            name = node.get("name", "")
            if name in implemented:
                drain(node)
                continue
            implemented.add(name)
            container(node, name)
        elif kind == "ObjCCategoryDecl":
            owner = (node.get("interface") or {}).get("name", "")
            category = node.get("name", "")
            if not category:
                # A class extension: its methods belong in the class itself;
                # public headers do not have them.
                drain(node)
                continue
            container(node, f"{owner} ({category})")
        elif kind == "FunctionDecl":
            has_body = any(c.get("kind") == "CompoundStmt" for c in node.get("inner", []) or [])
            if has_body or node.get("storageClass") == "static" or node.get("inline"):
                drain(node)
                continue
            name = node.get("name", "")
            if name in implemented:
                drain(node)
                continue
            implemented.add(name)
            qual = node.get("type", {}).get("qualType", "void (void)")
            returns = function_return(qual)
            params = [c for c in node.get("inner", []) or [] if c.get("kind") == "ParmVarDecl"]
            arguments = ", ".join(declare(p.get("type", {}).get("qualType", "int"), f"a{i}") for i, p in enumerate(params)) or "void"
            if node.get("variadic"):
                arguments += ", ..."
            result = {"qualType": returns, "desugaredQualType": returns}
            # A typedef'd struct prints by its name: ask the declaration.
            if returns not in ("void",) and not returns.endswith("*") and returns[:1].isupper() and "(" not in returns:
                body = "{ %s value; memset(&value, 0, sizeof(value)); return value; }" % returns
            else:
                body = body_for(result)
            out.append(f"{returns} {name}({arguments}) {body}")
            out.append("")
            drain(node)
        elif kind == "VarDecl" and node.get("storageClass") == "extern":
            name = node.get("name", "")
            if name in implemented:
                drain(node)
                continue
            implemented.add(name)
            type_info = node.get("type", {})
            text = type_info.get("qualType", "int")
            value = "{0}" if is_struct(type_info) else "0"
            out.append(f"{declare(text, name)} = {value};")
            out.append("")
            drain(node)
        else:
            drain(node)
    open(os.path.join(directory, "Stubs.m"), "w").write("\n".join(out))


# --- The walk ---------------------------------------------------------------

def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    report = "--report" in sys.argv
    checkout = os.path.abspath(args[0])
    kit = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "ios", "TelegramKit"))
    libraries = read_builds(checkout)
    by_module: dict[str, Library] = {}
    for library in libraries.values():
        if library.kind not in ("bundle", "filegroup"):
            by_module.setdefault(library.module, library)
    provided = declared_targets(os.path.join(kit, "Package.swift"))

    roots: list[str] = []
    standins: dict[str, list[str]] = {}
    left_out: set[str] = set()
    left_out_files: dict[str, set[str]] = {}
    resources: dict[str, list[str]] = {}
    linker_flags: dict[str, list[str]] = {}
    for line in open(os.path.join(kit, "Modules.roots")):
        line = line.split("#")[0].strip()
        if not line:
            continue
        if line.startswith("!"):
            name, _, deps = line[1:].partition(":")
            standins[name.strip()] = deps.split()
        elif line.startswith("-"):
            name, _, path = line[1:].partition(":")
            if path.strip():
                left_out_files.setdefault(name.strip(), set()).add(path.strip())
            else:
                left_out.add(name.strip())
        elif line.startswith("+"):
            name, _, path = line[1:].partition(":")
            resources.setdefault(name.strip(), []).append(path.strip())
        elif line.startswith("="):
            name, _, flags = line[1:].partition(":")
            linker_flags.setdefault(name.strip(), []).extend(flags.split())
        else:
            roots.append(line)

    taken: dict[str, Library] = {}
    missing: dict[str, set[str]] = {}
    todo = []
    for root in roots:
        library = by_module.get(root)
        if library is None:
            sys.exit(f"no module named {root} in the checkout")
        todo.append(library)
    for name, deps in standins.items():
        for dep in deps:
            if dep in by_module:
                todo.append(by_module[dep])
    while todo:
        library = todo.pop()
        if library.module in taken or library.module in provided or library.module in left_out:
            continue
        taken[library.module] = library
        if library.module in standins:
            continue
        for dep in as_list(library.attrs.get("deps")):
            target = libraries.get(resolve(dep, library.package))
            if target is not None and target.kind in ("bundle", "filegroup"):
                continue
            if target is None:
                name = dep.rsplit(":", 1)[-1].rsplit("/", 1)[-1]
                if name not in provided:
                    missing.setdefault(dep, set()).add(library.module)
                continue
            todo.append(target)

    def files_of(library: Library, keys=("srcs", "hdrs", "textual_hdrs")) -> list[str]:
        found: list[str] = []
        for key in keys:
            # `:Generated/X.swift` names a file the build generates in place.
            found += [f[1:] if f.startswith(":") else f for f in as_list(library.attrs.get(key))]
        dropped = left_out_files.get(library.module, set())
        return [f for f in found if f.endswith(SOURCE_SUFFIXES) and not f.startswith(("//", "@")) and f not in dropped and os.path.isfile(os.path.join(library.directory, f))]

    # A library with no files of its own (one that only wraps a native
    # archive) is no module here.
    for module in [m for m, l in taken.items() if m not in standins and not files_of(l)]:
        if os.path.isdir(os.path.join(kit, "Shims", module)):
            continue
        del taken[module]

    if report:
        total = 0
        for module, library in sorted(taken.items()):
            lines = 0
            for f in files_of(library):
                lines += sum(1 for _ in open(os.path.join(library.directory, f), errors="replace"))
            total += lines
            mark = "stand-in" if module in standins else library.kind
            print(f"{lines:8d} {mark:8s} {module}  ({library.package})")
        print(f"{len(taken)} modules, {total} lines")
        for dep, users in sorted(missing.items()):
            print(f"nothing provides {dep}: needed by {', '.join(sorted(users))}")
        return

    # The resource bundles the copied modules name, as folders of their files.
    bundles = os.path.join(kit, "Bundles")
    shutil.rmtree(bundles, ignore_errors=True)

    def resource_files(owner: Library, entries: list[str]) -> list[str]:
        found: list[str] = []
        for entry in entries:
            if entry.startswith((":", "//")):
                group = libraries.get(resolve(entry, owner.package))
                if group is not None and group.kind == "filegroup":
                    found += resource_files(group, as_list(group.attrs.get("srcs")))
                elif entry.startswith(":") and os.path.isfile(os.path.join(owner.directory, entry[1:])):
                    found.append(os.path.join(owner.directory, entry[1:]))
            elif os.path.isfile(os.path.join(owner.directory, entry)):
                found.append(os.path.join(owner.directory, entry))
        return found

    for module, library in sorted(taken.items()):
        # A module with a `+` line has its resources beside its sources instead.
        if module in standins or module in resources:
            continue
        for label in as_list(library.attrs.get("data")):
            bundle = libraries.get(resolve(label, library.package))
            if bundle is None or bundle.kind != "bundle":
                continue
            target = os.path.join(bundles, bundle.name)
            os.makedirs(target, exist_ok=True)
            for f in resource_files(bundle, as_list(bundle.attrs.get("resources"))):
                shutil.copy2(f, os.path.join(target, os.path.basename(f)))
            # structured_resources keep their folders.
            for f in as_list(bundle.attrs.get("structured_resources")):
                source = os.path.join(bundle.directory, f)
                if os.path.isfile(source):
                    os.makedirs(os.path.dirname(os.path.join(target, f)), exist_ok=True)
                    shutil.copy2(source, os.path.join(target, f))

    # The copy before this one is set aside, not deleted: a file that comes out
    # the same is put back as the file it was (below), so a build sees only
    # what changed.
    aside = os.path.join(kit, ".previous")
    shutil.rmtree(aside, ignore_errors=True)
    previous = os.path.join(kit, "Modules.json")
    if os.path.exists(previous):
        for module in json.load(open(previous)):
            if module["path"].startswith(("Sources/", "Standins/")) and os.path.isdir(os.path.join(kit, module["path"])):
                os.makedirs(os.path.dirname(os.path.join(aside, module["path"])), exist_ok=True)
                os.rename(os.path.join(kit, module["path"]), os.path.join(aside, module["path"]))
    modules = []
    for module, library in sorted(taken.items()):
        attrs = library.attrs
        standin = module in standins
        includes = as_list(attrs.get("includes"))
        if isinstance(attrs.get("strip_include_prefix"), str):
            includes.append(attrs["strip_include_prefix"])
        if not includes:
            public = files_of(library, keys=("hdrs",))
            if public:
                includes = [os.path.commonpath([os.path.dirname(f) for f in public]) or "."]
        if standin:
            headers = files_of(library, keys=("hdrs", "textual_hdrs"))
            shim = os.path.join(kit, "Shims", module)
            if not headers or os.path.isdir(shim):
                path = f"Shims/{module}"
                if not os.path.isdir(shim):
                    print(f"stand-in {module} has no headers: write it under {path}/")
                written = [name for _, _, names in os.walk(shim) for name in names]
                kind = "swift" if library.kind == "swift" or any(name.endswith(".swift") for name in written) else "objc"
                shutil.rmtree(os.path.join(kit, "Standins", module), ignore_errors=True)
                includes = []
            else:
                path = f"Standins/{module}"
                kind = "objc"
                target = os.path.join(kit, path)
                shutil.rmtree(target, ignore_errors=True)
                for f in headers:
                    destination = os.path.join(target, f)
                    os.makedirs(os.path.dirname(destination), exist_ok=True)
                    shutil.copy2(os.path.join(library.directory, f), destination)
                extra = []
                for dep in standins[module]:
                    owner = taken.get(dep)
                    if owner is not None:
                        for include in as_list(owner.attrs.get("includes")):
                            extra.append(os.path.join(owner.directory, include))
                write_stubs(target, includes[0] if includes else "", headers, extra)
            dependencies = [d for d in standins[module] if d in taken or d in provided]
        else:
            path = f"Sources/{module}"
            kind = "swift" if library.kind == "swift" else "objc"
            target = os.path.join(kit, path)
            shutil.rmtree(target, ignore_errors=True)
            for f in files_of(library):
                destination = os.path.join(target, f)
                os.makedirs(os.path.dirname(destination), exist_ok=True)
                shutil.copy2(os.path.join(library.directory, f), destination)
            for folder in resources.get(module, []):
                shutil.copytree(os.path.join(library.directory, folder), os.path.join(target, folder), dirs_exist_ok=True)
            if not any(f.endswith((".swift", ".m", ".mm", ".c", ".cpp", ".cc")) for f in files_of(library)):
                with open(os.path.join(target, "HeadersOnly.c"), "w") as file:
                    file.write("// Written by vendor_telegram_modules.py: this module is headers alone, and a\n// package target needs a source to be linked.\n")
            # Replacements/<module>/<path>: this app's file in the place of
            # Telegram's at that path (each says why at its top).
            replacement = os.path.join(kit, "Replacements", module)
            if os.path.isdir(replacement):
                shutil.copytree(replacement, target, dirs_exist_ok=True)
            # Patches/Modules/<module>.patch: the lines of Telegram's files this
            # app's compiler needs written differently, or that show what this
            # app has nothing behind (each says why). A file's name ends in a
            # tab, as patch(1) needs for a name with spaces.
            patch = os.path.join(kit, "Patches", "Modules", f"{module}.patch")
            if os.path.isfile(patch):
                subprocess.run(["patch", "-p1", "-s", "--no-backup-if-mismatch", "-d", target, "-i", patch], check=True)
            os.makedirs(target, exist_ok=True)
            dependencies = []
            for dep in as_list(attrs.get("deps")):
                found = libraries.get(resolve(dep, library.package))
                name = found.module if found else dep.rsplit(":", 1)[-1].rsplit("/", 1)[-1]
                if (name in taken or name in provided) and name != module and name not in dependencies:
                    dependencies.append(name)
        if kind == "objc" and not path.startswith("Shims/"):
            # SwiftPM refuses a header folder where `<module>.h` has folders
            # beside it; there the module is the whole folder, said outright.
            public = os.path.join(kit, path, includes[0] if includes else ".")
            entries = os.listdir(public) if os.path.isdir(public) else []
            folders = [e for e in entries if os.path.isdir(os.path.join(public, e))]
            flat = f"{module}.h" in entries and folders
            nested = os.path.isfile(os.path.join(public, module, f"{module}.h")) and len(entries) > 1
            listed = [f for f in files_of(library, keys=("hdrs",)) if f.endswith(".h")] if library.kind == "objc" else []
            if listed:
                # An objc_library's module is every header it names, as
                # Bazel's module map has it.
                root_folder = os.path.join(kit, path)
                with open(os.path.join(public, "module.modulemap"), "w") as handle:
                    handle.write(f"module {module} {{\n")
                    for header in listed:
                        handle.write(f"    header \"{os.path.relpath(os.path.join(root_folder, header), public)}\"\n")
                    handle.write("    export *\n}\n")
            elif flat or nested:
                umbrella = f"{module}.h" if flat else f"{module}/{module}.h"
                with open(os.path.join(public, "module.modulemap"), "w") as handle:
                    handle.write(f"module {module} {{\n    umbrella header \"{umbrella}\"\n    export *\n}}\n")
        copts = as_list(attrs.get("copts"))
        frameworks = as_list(attrs.get("sdk_frameworks")) + as_list(attrs.get("weak_sdk_frameworks"))
        if module == "OpusBinding" and path.startswith("Shims/") and "AVFoundation" not in frameworks:
            frameworks.append("AVFoundation")
        modules.append({
            "name": module,
            "path": path,
            "kind": kind,
            "dependencies": sorted(dependencies),
            "defines": [c[2:].replace('\\"', '"') for c in copts if c.startswith("-D")] + as_list(attrs.get("defines")),
            "includes": includes,
            "frameworks": frameworks,
            "libraries": [re.sub(r"^lib", "", l) for l in as_list(attrs.get("sdk_dylibs"))],
            "flags": [c for c in copts if c == "-fno-objc-arc" or c.startswith("-std=")],
            "swiftFlags": ["-swift-version", "6"] if "-swift-version" in copts and copts[copts.index("-swift-version") + 1] == "6" else [],
            "resources": [] if standin else resources.get(module, []),
            "linkerFlags": linker_flags.get(module, []),
            "searchPaths": [],
            "_include": [c[2:].rstrip("/") for c in copts if c.startswith("-I") and len(c) > 2],
            "_package": library.package,
        })
    # -I<folder from the workspace root>: the folder where its files went,
    # in this module or in another's.
    places = sorted(((m["_package"], m["path"]) for m in modules if not m["path"].startswith("Shims/")), key=lambda place: -len(place[0]))
    for module in modules:
        own = os.path.join(kit, module["path"])
        for folder in module.pop("_include"):
            for package, path in places:
                if folder != package and not folder.startswith(package + "/"):
                    continue
                found = os.path.normpath(os.path.join(kit, path, os.path.relpath(folder, package)))
                if os.path.isdir(found):
                    relative = os.path.relpath(found, own)
                    if relative not in module["searchPaths"]:
                        module["searchPaths"].append(relative)
                    break
        del module["_package"]
    # Bazel hands every folder in `includes` to whatever depends on the module,
    # however far up; SwiftPM hands on only the first (publicHeadersPath).
    by_name = {m["name"]: m for m in modules}
    for module in modules:
        if module["kind"] != "objc":
            continue
        own = os.path.join(kit, module["path"])
        seen, queue = set(), list(module["dependencies"])
        while queue:
            name = queue.pop()
            if name in seen or name not in by_name:
                continue
            seen.add(name)
            other = by_name[name]
            queue.extend(other["dependencies"])
            for include in other["includes"][1:]:
                relative = os.path.relpath(os.path.join(kit, other["path"], include), own)
                if relative not in module["searchPaths"]:
                    module["searchPaths"].append(relative)
    with open(previous, "w") as handle:
        json.dump(modules, handle, indent=1, sort_keys=True)
        handle.write("\n")
    for folder, _, names in os.walk(aside):
        for name in names:
            before = os.path.join(folder, name)
            after = os.path.join(kit, os.path.relpath(before, aside))
            if not os.path.isfile(after) or os.path.islink(after):
                continue
            if filecmp.cmp(before, after, shallow=False):
                os.replace(before, after)
            else:
                # The compiler goes by dates, and Telegram's are old: a file a
                # patch changed, or one put back as Telegram's, is dated now.
                os.utime(after)
    shutil.rmtree(aside, ignore_errors=True)
    # SwiftPM keeps what a manifest evaluated to by the manifest's text, so the
    # manifest carries the table's digest: a changed table is a changed manifest.
    digest = hashlib.sha256(open(os.path.join(kit, "Modules.json"), "rb").read()).hexdigest()[:16]
    manifest = os.path.join(kit, "Package.swift")
    text = open(manifest).read()
    text = re.sub(r"(?m)^// Modules\.json [0-9a-f]+$", f"// Modules.json {digest}", text)
    open(manifest, "w").write(text)
    print(f"copied {len(modules)} modules by Telegram's BUILD files ({len(standins)} stand-ins)")
    for dep, users in sorted(missing.items()):
        print(f"nothing provides {dep}: needed by {', '.join(sorted(users))}")


if __name__ == "__main__":
    main()
