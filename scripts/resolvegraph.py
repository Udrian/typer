import json
import errno
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy

from scripts import dependencies, moduleinfo, product


@contextmanager
def cacheLock(cachePath):
    os.makedirs(cachePath, exist_ok=True)
    with open(os.path.join(cachePath, ".typeo-graph.lock"), "a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EDEADLK):
                        raise
                    time.sleep(0.1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def versionKey(version):
    parts = [int(value) for value in re.findall(r"\d+", version)]
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def modulePath(cachePath, dependency):
    if dependency.local:
        return dependency.version
    return os.path.join(cachePath, dependency.author, dependency.name, dependency.version)


def readProduct(dependency, cachePath):
    path = modulePath(cachePath, dependency)
    if os.path.isfile(os.path.join(path, "typeo.json")):
        return product.load(path)
    if dependency.local:
        raise FileNotFoundError("Local module '{}' has no typeo.json in '{}'".format(dependency.name, path))
    data = moduleinfo.fetch(dependency.author, dependency.name, dependency.version, cachePath)
    if data is None:
        raise ValueError("Could not fetch typeo.json for '{}@{}-{}'".format(
            dependency.author, dependency.name, dependency.version))
    return product.Product(data, path)


def applicableDependencies(current, path, runtime):
    types = [sub.type for sub in current.projects]
    for item in current.dependencies:
        if item.nuget or (item.projectTypes and not any(tag in types for tag in item.projectTypes)
                          and not item.usesMainAsDev(types)):
            continue
        dependency = deepcopy(item)
        if dependency.local:
            dependency.version = os.path.abspath(os.path.join(dependencies.localBase(path), dependency.version))
        isRuntime = runtime and all(tag == "dev" for tag in dependency.projectTypes)
        yield dependency, isRuntime


def choose(selected, candidate, runtime):
    key = (candidate.author, candidate.name)
    previous = selected.get(key)
    if previous is not None:
        old, oldRuntime = previous
        if (old.local and candidate.local and runtime == oldRuntime
                and os.path.normcase(old.version) != os.path.normcase(candidate.version)):
            raise ValueError("Conflicting local overrides for '{}'".format(candidate.name))
        if candidate.name != "TypeD" and runtime != oldRuntime:
            replace = runtime
        else:
            replace = (candidate.local and not old.local
                       or not old.local and not candidate.local
                       and versionKey(candidate.version) > versionKey(old.version))
        if not replace:
            candidate = old
        runtime = runtime or oldRuntime
    selected[key] = (candidate, runtime)
    return candidate, runtime


def selectionIdentity(selection):
    return frozenset((key, item.version, item.local, runtime)
                     for key, (item, runtime) in selection.items())


def select(projectPath, cachePath):
    selected = {}
    pending = list(applicableDependencies(product.load(projectPath), projectPath, True))
    visited = set()
    descriptions = {}

    with ThreadPoolExecutor(max_workers=8) as executor:
        while pending:
            nextProducts = []
            for candidate, runtime in pending:
                candidate, runtime = choose(selected, candidate, runtime)
                identity = (candidate.author, candidate.name, candidate.version, candidate.local, runtime)
                if identity not in visited:
                    visited.add(identity)
                    nextProducts.append((candidate, runtime))
            nextProducts = [(candidate, runtime) for candidate, runtime in nextProducts
                            if selected[(candidate.author, candidate.name)] == (candidate, runtime)]
            pending = []
            products = list(executor.map(lambda pair: readProduct(pair[0], cachePath), nextProducts))
            for (candidate, runtime), current in zip(nextProducts, products):
                descriptions[(candidate.author, candidate.name, candidate.version, candidate.local)] = current
                path = modulePath(cachePath, candidate)
                pending.extend(applicableDependencies(current, path, runtime and candidate.name != "TypeD"))

    reachable = {}
    pending = list(applicableDependencies(product.load(projectPath), projectPath, True))
    while pending:
        requested, runtime = pending.pop()
        key = (requested.author, requested.name)
        candidate, _ = selected[key]
        previous = reachable.get(key)
        if previous is not None and (previous[1] or not runtime):
            continue
        reachable[key] = (candidate, runtime)
        identity = (candidate.author, candidate.name, candidate.version, candidate.local)
        current = descriptions[identity]
        pending.extend(applicableDependencies(current, modulePath(cachePath, candidate),
                                              runtime and candidate.name != "TypeD"))
    seen = set()
    while True:
        identity = selectionIdentity(reachable)
        if identity in seen:
            raise ValueError("Module selection does not converge")
        seen.add(identity)
        requirements = {}
        pending = list(applicableDependencies(product.load(projectPath), projectPath, True))
        visited = set()
        while pending:
            requested, runtime = pending.pop()
            key = (requested.author, requested.name)
            choose(requirements, requested, runtime)
            candidate = reachable.get(key, (requested, runtime))[0]
            visit = (key, candidate.version, candidate.local, runtime)
            if visit in visited:
                continue
            visited.add(visit)
            description = (candidate.author, candidate.name, candidate.version, candidate.local)
            if description not in descriptions:
                descriptions[description] = readProduct(candidate, cachePath)
            pending.extend(applicableDependencies(descriptions[description], modulePath(cachePath, candidate),
                                                  runtime and candidate.name != "TypeD"))
        if selectionIdentity(requirements) == identity:
            return requirements
        reachable = requirements


def download(dependency, cachePath):
    destination = modulePath(cachePath, dependency)
    if dependency.local or os.path.isdir(destination):
        return
    parent = os.path.dirname(destination)
    os.makedirs(parent, exist_ok=True)
    print("Downloading '{}-{}'".format(dependency.name, dependency.version), flush=True)
    with tempfile.TemporaryDirectory(prefix=".typeo-download-", dir=parent) as temporary:
        archive = os.path.join(temporary, "module.zip")
        url = "https://github.com/{}/{}/archive/refs/tags/{}.zip".format(
            dependency.author, dependency.name, dependency.version)
        urllib.request.urlretrieve(url, archive)
        with zipfile.ZipFile(archive) as source:
            expected = "{}-{}/".format(dependency.name.lower(), dependency.version)
            for entry in source.infolist():
                name = entry.filename.replace("\\", "/")
                if not name.startswith(expected) or ".." in name.split("/"):
                    raise ValueError("Unexpected path in module archive: {}".format(entry.filename))
            source.extractall(temporary)
        extracted = os.path.join(temporary, "{}-{}".format(dependency.name.lower(), dependency.version))
        if not os.path.isfile(os.path.join(extracted, "typeo.json")):
            raise ValueError("Downloaded module '{}' has no typeo.json".format(dependency.name))
        with open(os.path.join(extracted, ".typeo-pending-generation"), "w", encoding="utf-8"):
            pass
        try:
            os.rename(extracted, destination)
        except FileExistsError:
            if not os.path.isfile(os.path.join(destination, "typeo.json")):
                raise


def prepare(projectPath, cachePath):
    projectPath = os.path.abspath(projectPath)
    cachePath = os.path.abspath(cachePath or moduleinfo.defaultCachePath())
    for attempt in range(16):
        selection = select(projectPath, cachePath)
        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(lambda pair: download(pair[0], cachePath), selection.values()))
        confirmed = select(projectPath, cachePath)
        if {(key, value[0].version, value[0].local, value[1]) for key, value in selection.items()} == {
                (key, value[0].version, value[0].local, value[1]) for key, value in confirmed.items()}:
            break
    else:
        raise ValueError("Module selection did not converge after downloading module manifests")

    typer = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "typer.py")
    for selected, _ in confirmed.values():
        if selected.local:
            continue
        path = modulePath(cachePath, selected)
        marker = os.path.join(path, ".typeo-pending-generation")
        current = product.load(path)
        if os.path.isfile(marker) or any(not os.path.isfile(os.path.join(path, sub.csprojPath)) for sub in current.projects):
            print("Generating '{}'".format(selected.name), flush=True)
            subprocess.run([sys.executable, typer, "generate", "-p", path, "-c", cachePath,
                            "--projectsOnly"], check=True)
            if os.path.isfile(marker):
                os.remove(marker)
    return confirmed, cachePath


def entries(selection):
    return [{"Author": item.author, "Name": item.name,
             "Version": item.version + (";local" if item.local else ""),
             "Runtime": runtime and item.name != "TypeD"}
            for item, runtime in selection.values()]
