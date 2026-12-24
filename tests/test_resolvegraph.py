import json
import os
import threading
import unittest
import zipfile
from unittest import mock

from scripts import product, resolvegraph
from tests.support import TempDirTestCase


class GraphSelectionTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.project = self.writeTypeO("game", {"name": "Game", "version": "1.0", "dependencies": [
            "Udrian@A-1.0", "Udrian@B-1.0"]})
        self.cache = self.path("cache")

    def metadata(self, author, name, version, cachePath):
        dependencies = {
            ("A", "1.0"): ["Udrian@Old-1.0", "Udrian@TypeD-1.0;dev"],
            ("A", "2.0"): ["Udrian@TypeD-2.0;dev"],
            ("B", "1.0"): ["Udrian@A-2.0", "Udrian@TypeD-1.0;dev"],
        }
        return {"name": name, "version": version, "dependencies": dependencies.get((name, version), [])}

    def test_selects_highest_versions_and_discards_unreachable_old_dependencies(self):
        with mock.patch("scripts.resolvegraph.moduleinfo.fetch", side_effect=self.metadata):
            selection = resolvegraph.select(self.project, self.cache)
        self.assertEqual({name: value[0].version for (_, name), value in selection.items()},
                         {"A": "2.0", "B": "1.0", "TypeD": "2.0"})
        self.assertFalse(next(entry["Runtime"] for entry in resolvegraph.entries(selection) if entry["Name"] == "TypeD"))

    def test_local_override_takes_priority_over_higher_remote_version(self):
        local = self.writeTypeO("local", {"name": "A", "version": "1.0"})
        self.write("game/typeo_override.json", json.dumps(["Udrian@A-{};local".format(local)]))
        with mock.patch("scripts.resolvegraph.moduleinfo.fetch", side_effect=self.metadata):
            selection = resolvegraph.select(self.project, self.cache)
        self.assertEqual(selection[("Udrian", "A")][0].version, local)
        self.assertTrue(selection[("Udrian", "A")][0].local)

    def test_missing_manifest_fails_explicitly(self):
        with mock.patch("scripts.resolvegraph.moduleinfo.fetch", return_value=None):
            with self.assertRaisesRegex(ValueError, "Could not fetch typeo.json"):
                resolvegraph.select(self.project, self.cache)

    def test_discards_versions_required_only_by_superseded_modules(self):
        def metadata(author, name, version, cachePath):
            references = {
                ("A", "1.0"): ["Udrian@TypeD-3.0;dev"],
                ("A", "2.0"): ["Udrian@TypeD-1.0;dev"],
                ("B", "1.0"): ["Udrian@A-2.0"],
            }
            return {"name": name, "version": version, "dependencies": references.get((name, version), [])}

        with mock.patch("scripts.resolvegraph.moduleinfo.fetch", side_effect=metadata):
            selection = resolvegraph.select(self.project, self.cache)
        self.assertEqual(selection[("Udrian", "TypeD")][0].version, "1.0")

    def test_reports_oscillating_requirements(self):
        def metadata(author, name, version, cachePath):
            references = {
                ("A", "1.0"): ["Udrian@B-2.0"],
                ("B", "2.0"): ["Udrian@A-2.0"],
            }
            return {"name": name, "version": version, "dependencies": references.get((name, version), [])}

        with mock.patch("scripts.resolvegraph.moduleinfo.fetch", side_effect=metadata):
            with self.assertRaisesRegex(ValueError, "does not converge"):
                resolvegraph.select(self.project, self.cache)

    def test_cyclic_dependencies_with_stable_versions_terminate(self):
        def metadata(author, name, version, cachePath):
            references = {"A": ["Udrian@B-1.0"], "B": ["Udrian@A-1.0"]}
            return {"name": name, "version": version, "dependencies": references.get(name, [])}

        with mock.patch("scripts.resolvegraph.moduleinfo.fetch", side_effect=metadata):
            selection = resolvegraph.select(self.project, self.cache)
        self.assertEqual(set(selection), {("Udrian", "A"), ("Udrian", "B")})


class DownloadTests(TempDirTestCase):
    def test_downloads_are_parallel_and_generates_after_all_archives_arrive(self):
        project = self.writeTypeO("game", {"name": "Game", "version": "1.0", "dependencies": [
            "Udrian@A-1.0", "Udrian@B-1.0"]})
        cache = self.path("cache")
        barrier = threading.Barrier(2, timeout=5)

        def metadata(author, name, version, cachePath):
            return {"name": name, "version": version}

        def download(url, destination):
            barrier.wait()
            name = url.split("/")[-5].lower()
            with zipfile.ZipFile(destination, "w") as archive:
                archive.writestr("{0}-1.0/typeo.json".format(name),
                                 json.dumps({"name": name.upper(), "version": "1.0"}))

        def generate(argv, check):
            self.assertTrue(os.path.isfile(os.path.join(cache, "Udrian", "A", "1.0", "typeo.json")))
            self.assertTrue(os.path.isfile(os.path.join(cache, "Udrian", "B", "1.0", "typeo.json")))

        with mock.patch("scripts.resolvegraph.moduleinfo.fetch", side_effect=metadata), \
                mock.patch("scripts.resolvegraph.urllib.request.urlretrieve", side_effect=download), \
                mock.patch("scripts.resolvegraph.subprocess.run", side_effect=generate) as run:
            selection, _ = resolvegraph.prepare(project, cache)
        self.assertEqual(len(selection), 2)
        self.assertEqual(run.call_count, 2)
        self.assertTrue(all("--projectsOnly" in call.args[0] for call in run.call_args_list))

    def test_bad_archive_does_not_publish_partial_cache_directory(self):
        target = self.path("cache")
        def download(url, destination):
            with zipfile.ZipFile(destination, "w") as archive:
                archive.writestr("a-1.0/../../escape", "bad")

        with mock.patch("scripts.resolvegraph.urllib.request.urlretrieve", side_effect=download):
            with self.assertRaisesRegex(ValueError, "Unexpected path"):
                resolvegraph.download(product.Dependency("Udrian@A-1.0"), target)
        self.assertFalse(os.path.exists(self.path("cache", "Udrian", "A", "1.0")))


if __name__ == "__main__":
    unittest.main()
