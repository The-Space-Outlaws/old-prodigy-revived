import unittest

import download_daboss_assets as downloader


class BuildJobsTests(unittest.TestCase):
    def test_handles_case_variant_local_atlas_and_explicit_spine_json(self):
        entries = {
            "login": {
                "type": "localatlas",
                "base": "https://example.test/images/",
                "key": "general-login",
                "v": "1",
            },
            "spine-creature-levelup": {
                "type": "spine",
                "base": "images/spine/",
                "json": "fx/creature-levelup/creature-levelup.json",
            },
        }

        jobs, problems = downloader.build_jobs(
            downloader.DEFAULT_ASSETS_LOCATION,
            entries,
            downloader.ASSET_TYPES,
        )

        self.assertEqual(problems, [])
        self.assertEqual(
            {job["path"] for job in jobs},
            {
                "images/general-login/1/general-login.png",
                "images/general-login/1/general-login.json",
                "images/spine/fx/creature-levelup/creature-levelup.json",
            },
        )

    def test_type_filter_is_case_insensitive(self):
        jobs, problems = downloader.build_jobs(
            downloader.DEFAULT_ASSETS_LOCATION,
            {
                "login": {
                    "type": "localatlas",
                    "base": "images/",
                    "key": "login",
                    "v": "1",
                }
            },
            {"localAtlas"},
        )

        self.assertEqual(problems, [])
        self.assertEqual(len(jobs), 2)

    def test_reports_asset_entries_without_a_static_download_url(self):
        jobs, problems = downloader.build_jobs(
            downloader.DEFAULT_ASSETS_LOCATION,
            {"question-renderer": {"type": "script", "fullURL": ""}},
            downloader.ASSET_TYPES,
        )

        self.assertEqual(jobs, [])
        self.assertEqual(
            problems,
            ["question-renderer (script): empty fullURL"],
        )


if __name__ == "__main__":
    unittest.main()
