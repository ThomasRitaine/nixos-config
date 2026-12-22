#!/usr/bin/env python3
"""Unit tests for Cinemistou parental-rating parser, overrides, DTO updates, and tier policies."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CINEMISTOU_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CINEMISTOU_DIR))

import ratings  # noqa: E402


class TestRatingParsers(unittest.TestCase):
    def test_fr_parser_and_prefixes(self) -> None:
        self.assertEqual(ratings.parse_fr_cert("FR-TP"), 0)
        self.assertEqual(ratings.parse_fr_cert("FR-U"), 0)
        self.assertEqual(ratings.parse_fr_cert("Tous Publics"), 0)
        self.assertEqual(ratings.parse_fr_cert("Tout public"), 0)
        self.assertEqual(ratings.parse_fr_cert("0+"), 0)
        self.assertEqual(ratings.parse_fr_cert("6+"), 6)
        self.assertEqual(ratings.parse_fr_cert("FR-10"), 10)
        self.assertEqual(ratings.parse_fr_cert("-12"), 12)
        self.assertEqual(ratings.parse_fr_cert("FR-12"), 12)
        self.assertEqual(ratings.parse_fr_cert("16"), 16)
        self.assertEqual(ratings.parse_fr_cert("FR-18"), 18)
        self.assertIsNone(ratings.parse_fr_cert("FR-NR"))
        self.assertIsNone(ratings.parse_fr_cert("NR"))
        self.assertIsNone(ratings.parse_fr_cert("Public averti"))
        self.assertIsNone(ratings.parse_fr_cert("PUBLIC AVERTI"))
        self.assertIsNone(ratings.parse_fr_cert(""))

    def test_us_gb_de_parsers(self) -> None:
        self.assertEqual(ratings.parse_us_cert("G"), 0)
        self.assertEqual(ratings.parse_us_cert("TV-Y7-FV"), 6)
        self.assertEqual(ratings.parse_us_cert("PG", family_pg=True), 6)
        self.assertEqual(ratings.parse_us_cert("PG", family_pg=False), 10)
        self.assertEqual(ratings.parse_us_cert("TV-PG-DLV", family_pg=False), 10)
        self.assertEqual(ratings.parse_us_cert("PG-13"), 12)
        self.assertEqual(ratings.parse_us_cert("TV-14-V"), 12)
        self.assertEqual(ratings.parse_us_cert("R"), 16)
        self.assertEqual(ratings.parse_us_cert("TV-MA-LSV"), 16)
        self.assertEqual(ratings.parse_us_cert("NC-17"), 18)
        self.assertIsNone(ratings.parse_us_cert("Tout public"))

        self.assertEqual(ratings.parse_gb_cert("U"), 0)
        self.assertEqual(ratings.parse_gb_cert("PG", family_pg=True), 6)
        self.assertEqual(ratings.parse_gb_cert("12A"), 12)
        self.assertEqual(ratings.parse_gb_cert("15"), 16)
        self.assertEqual(ratings.parse_gb_cert("18"), 18)

        self.assertEqual(ratings.parse_de_cert("0"), 0)
        self.assertEqual(ratings.parse_de_cert("FSK 6"), 6)
        self.assertEqual(ratings.parse_de_cert("12"), 12)
        self.assertEqual(ratings.parse_de_cert("16"), 16)
        self.assertEqual(ratings.parse_de_cert("18"), 18)

    def test_malformed_negative_official_rating_fix(self) -> None:
        self.assertEqual(ratings.normalize_malformed_official_rating("-12"), "FR-12")
        self.assertEqual(ratings.normalize_malformed_official_rating("-10"), "FR-10")
        self.assertIsNone(ratings.normalize_malformed_official_rating("FR-12"))
        self.assertIsNone(ratings.normalize_malformed_official_rating("PG-13"))
        self.assertIsNone(ratings.normalize_malformed_official_rating(None))


class TestComputeEffectiveRating(unittest.TestCase):
    def test_conservative_max_across_countries(self) -> None:
        res = ratings.compute_effective_rating(
            media_type="movie",
            tmdb_id="20504",
            tmdb_certs={"FR": ["U"], "US": ["R"], "GB": ["15"], "DE": ["16"]},
            genres={28},
        )
        self.assertEqual(res["rating"], "16")
        self.assertEqual(res["source"], "tmdb")
        self.assertFalse(res["needs_review"])

    def test_family_pg_vs_non_family_pg(self) -> None:
        coco = ratings.compute_effective_rating(
            media_type="movie",
            tmdb_id="354912",
            tmdb_certs={"FR": ["TP"], "US": ["PG"], "GB": ["PG"], "DE": ["0"]},
            genres={ratings.GENRE_ANIMATION, ratings.GENRE_FAMILY},
        )
        self.assertEqual(coco["rating"], "6+")

        star_wars = ratings.compute_effective_rating(
            media_type="movie",
            tmdb_id="11",
            tmdb_certs={"FR": ["TP"], "US": ["PG"], "GB": ["U"], "DE": ["6"]},
            genres={12, 28, 878},
        )
        self.assertEqual(star_wars["rating"], "10")

        # Animation PG overridden when another country rates >=12.
        edgy_anim = ratings.compute_effective_rating(
            media_type="movie",
            tmdb_id="999",
            tmdb_certs={"FR": ["TP"], "US": ["PG"], "DE": ["12"]},
            genres={ratings.GENRE_ANIMATION},
        )
        self.assertEqual(edgy_anim["rating"], "12")

    def test_only_fr_zero_flags_review(self) -> None:
        res = ratings.compute_effective_rating(
            media_type="movie",
            tmdb_id="14645",
            tmdb_certs={"FR": ["TP"]},
            genres={35},
        )
        self.assertEqual(res["rating"], "0+")
        self.assertTrue(res["needs_review"])

    def test_override_precedence_and_name_fallback_only_without_provider_ids(self) -> None:
        overrides = {
            "movie:tmdb:9522": {"rating": "18", "reason": "Manual"},
            "series:name:Burning Love (FR)": {"rating": "16", "reason": "Unlinked"},
        }
        hit = ratings.compute_effective_rating(
            media_type="movie",
            tmdb_id="9522",
            tmdb_certs={"FR": ["TP"], "US": ["G"]},
            overrides=overrides,
        )
        self.assertEqual(hit["rating"], "18")
        self.assertEqual(hit["source"], "override:movie:tmdb:9522")

        # Name fallback works when no provider IDs exist.
        unlinked = ratings.compute_effective_rating(
            media_type="series",
            name="Burning Love (FR)",
            overrides=overrides,
        )
        self.assertEqual(unlinked["rating"], "16")
        self.assertEqual(unlinked["source"], "override:series:name:Burning Love (FR)")

        # Name fallback must NOT trigger if a provider ID is present.
        with_id = ratings.compute_effective_rating(
            media_type="series",
            tvdb_id="12345",
            name="Burning Love (FR)",
            overrides=overrides,
        )
        self.assertIsNone(with_id["rating"])
        self.assertEqual(with_id["source"], "unrated")

    def test_shipped_overrides_file_is_valid(self) -> None:
        path = CINEMISTOU_DIR / "ratings-overrides.json"
        ov = ratings.load_overrides(path)
        self.assertIn("movie:tmdb:116741", ov)
        self.assertIn("movie:tmdb:9522", ov)
        self.assertIn("movie:tmdb:14645", ov)
        self.assertIn("series:name:Burning Love (FR)", ov)
        for key, meta in ov.items():
            self.assertIn(meta["rating"], ratings.CANONICAL_RATINGS, f"bad rating for {key}")

    def test_invalid_override_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text(json.dumps({"overrides": {"movie:tmdb:1": {"rating": "PG-13"}}}), encoding="utf-8")
            with self.assertRaises(ValueError):
                ratings.load_overrides(bad)

    def test_missing_explicit_overrides_raises(self) -> None:
        with self.assertRaises(FileNotFoundError):
            ratings.load_overrides("/nonexistent/overrides.json")
        with mock.patch.dict("os.environ", {"CINEMISTOU_RATINGS_OVERRIDES": "/nonexistent/env.json"}):
            with self.assertRaises(FileNotFoundError):
                ratings.load_overrides()

    def test_sync_single_item_fails_closed_on_tmdb_error_or_unconfigured(self) -> None:
        fake_jf = mock.Mock()
        err_tmdb = mock.Mock()
        err_tmdb.is_configured.return_value = True
        err_tmdb.fetch_movie_ratings.side_effect = RuntimeError("TMDB timeout")

        res_err = ratings.sync_single_item(
            fake_jf,
            err_tmdb,
            item_id="m1",
            media_type="movie",
            tmdb_id="20504",
            fallback_cert="G",
            official_rating="FR-U",
            overrides={},
            apply=True,
        )
        self.assertIsNone(res_err["custom_rating"])
        self.assertEqual(res_err["source"], "tmdb_error")
        self.assertFalse(res_err["applied"])
        self.assertIn("TMDB timeout", res_err["error"])
        fake_jf.update_item_rating.assert_not_called()

        unconf_tmdb = mock.Mock()
        unconf_tmdb.is_configured.return_value = False
        res_unconf = ratings.sync_single_item(
            fake_jf,
            unconf_tmdb,
            item_id="m1",
            media_type="movie",
            tmdb_id="20504",
            fallback_cert="G",
            official_rating="FR-U",
            overrides={},
            apply=True,
        )
        self.assertIsNone(res_unconf["custom_rating"])
        self.assertEqual(res_unconf["source"], "tmdb_unconfigured")
        self.assertFalse(res_unconf["applied"])
        fake_jf.update_item_rating.assert_not_called()

        # Explicit opt-in allows fallback on error.
        res_opt = ratings.sync_single_item(
            fake_jf,
            err_tmdb,
            item_id="m1",
            media_type="movie",
            tmdb_id="20504",
            official_rating="FR-U",
            overrides={},
            apply=False,
            allow_fallback_on_error=True,
        )
        self.assertEqual(res_opt["custom_rating"], "0+")
        self.assertEqual(res_opt["source"], "jellyfin_official")

    def test_tmdb_cache_ttl_and_empty_not_cached_and_http_error_closed(self) -> None:
        import urllib.error

        client = ratings.TmdbClient(read_access_token="tok", cache_ttl=10.0, max_cache_entries=2)
        calls = {"n": 0}

        def fake_json(_url: str, **_kw: object) -> dict[str, object]:
            calls["n"] += 1
            if calls["n"] == 1:
                return {"genres": [], "release_dates": {"results": []}}
            return {
                "genres": [{"id": 16}],
                "release_dates": {"results": [{"iso_3166_1": "FR", "release_dates": [{"certification": "TP"}]}]},
            }

        with mock.patch.object(ratings, "_http_json", side_effect=fake_json):
            self.assertEqual(client.fetch_movie_ratings("100")[1], {})
            # Empty result must NOT be cached, so second call hits TMDB again.
            self.assertEqual(client.fetch_movie_ratings("100")[1], {"FR": ["TP"]})
            # Non-empty result IS cached.
            self.assertEqual(client.fetch_movie_ratings("100")[1], {"FR": ["TP"]})
            self.assertEqual(calls["n"], 2)

        # Force TTL expiration -> refetches.
        client._cache[("movie", "100")] = (0.0, ({16}, {"FR": ["TP"]}))
        with mock.patch.object(ratings, "_http_json", side_effect=fake_json):
            client.fetch_movie_ratings("100")
            self.assertEqual(calls["n"], 3)

        # Verify HTTPError is closed on 429 and 404.
        err_429 = urllib.error.HTTPError("https://api.themoviedb.org/3/x", 429, "Too Many", {}, None)
        err_429.close = mock.Mock()
        err_404 = urllib.error.HTTPError("https://api.themoviedb.org/3/x", 404, "Not Found", {}, None)
        err_404.close = mock.Mock()
        with (
            mock.patch.object(ratings, "_http_json", side_effect=[err_429, err_404]),
            mock.patch.object(ratings.time, "sleep", return_value=None),
        ):
            self.assertEqual(client._get("/movie/1"), {})
        err_429.close.assert_called_once()
        err_404.close.assert_called_once()


class TestDtoAndPolicyHelpers(unittest.TestCase):
    def test_build_updated_item_dto_preserves_metadata(self) -> None:
        original = {
            "Id": "abc",
            "Name": "The Office (US)",
            "Overview": "Paper company mockumentary",
            "Genres": ["Comedy"],
            "Tags": ["workplace"],
            "People": [{"Name": "Steve Carell", "Type": "Actor"}],
            "ProviderIds": {"Tmdb": "2316", "Tvdb": "73244"},
            "PremiereDate": "2005-03-24T00:00:00Z",
            "ProductionYear": 2005,
            "OfficialRating": "-12",
            "CustomRating": None,
            "LockData": False,
        }
        updated, changed = ratings.build_updated_item_dto(
            original,
            custom_rating="12",
            fix_official_rating="FR-12",
            add_tags=["Workplace", "sitcom"],
        )
        self.assertTrue(changed)
        self.assertEqual(updated["CustomRating"], "12")
        self.assertEqual(updated["OfficialRating"], "FR-12")
        self.assertEqual(updated["Tags"], ["workplace", "sitcom"])
        self.assertEqual(updated["Overview"], original["Overview"])
        self.assertEqual(updated["People"], original["People"])
        self.assertEqual(updated["ProviderIds"], original["ProviderIds"])
        self.assertEqual(updated["PremiereDate"], original["PremiereDate"])
        # Original dict must not be mutated.
        self.assertIsNone(original["CustomRating"])

        # Re-applying identical state reports unchanged.
        _, changed2 = ratings.build_updated_item_dto(
            updated,
            custom_rating="12",
            fix_official_rating="FR-12",
            add_tags=["sitcom"],
        )
        self.assertFalse(changed2)

    def test_build_tier_policy_excludes_recordings_and_livetv(self) -> None:
        folder_ids = {"movies": "id-movies", "shows": "id-shows"}
        base = {"IsAdministrator": False, "EnableAllFolders": True, "EnableLiveTvAccess": True}

        kid = ratings.build_tier_policy(base, "kids-6", folder_ids)
        self.assertEqual(kid["MaxParentalRating"], 6)
        self.assertIsNone(kid["MaxParentalSubRating"])
        self.assertFalse(kid["EnableLiveTvAccess"])
        self.assertFalse(kid["EnableLiveTvManagement"])
        self.assertFalse(kid["EnableAllFolders"])
        self.assertEqual(kid["EnabledFolders"], ["id-movies", "id-shows"])
        self.assertIn("Movie", kid["BlockUnratedItems"])
        self.assertIn("Series", kid["BlockUnratedItems"])
        self.assertIn("LiveTvChannel", kid["BlockUnratedItems"])
        self.assertIn("LiveTvProgram", kid["BlockUnratedItems"])
        valid_enum = {
            "Movie",
            "Trailer",
            "Series",
            "Music",
            "Book",
            "LiveTvChannel",
            "LiveTvProgram",
            "ChannelContent",
            "Other",
        }
        self.assertTrue(set(kid["BlockUnratedItems"]).issubset(valid_enum))
        self.assertNotIn("Season", kid["BlockUnratedItems"])
        self.assertNotIn("Episode", kid["BlockUnratedItems"])
        self.assertNotIn("Other", kid["BlockUnratedItems"])

        adult = ratings.build_tier_policy(kid, "adult", folder_ids)
        self.assertIsNone(adult["MaxParentalRating"])
        self.assertEqual(adult["BlockUnratedItems"], [])
        self.assertTrue(adult["EnableLiveTvAccess"])
        self.assertTrue(adult["EnableAllFolders"])
        self.assertEqual(adult["EnabledFolders"], [])

        # Missing required folder ('shows') must fail instead of silently locking to movies only.
        with self.assertRaises(RuntimeError):
            ratings.build_tier_policy(base, "kids-6", {"movies": "id-movies"})

    def test_dry_run_sync_and_profiles_never_post(self) -> None:
        fake_jf = mock.Mock()
        fake_jf.list_library_items.return_value = [
            {
                "id": "m1",
                "media_type": "movie",
                "name": "Aladdin",
                "year": 1992,
                "official_rating": "FR-TP",
                "custom_rating": None,
                "score": 0,
                "path": "/media/movies/Aladdin",
                "provider_ids": {"Tmdb": "812"},
            }
        ]
        fake_jf.list_users.return_value = [
            {"Id": "u-admin", "Name": "thomas", "Policy": {"IsAdministrator": True}}
        ]
        fake_jf.get_library_folder_ids.return_value = {"movies": "fm", "shows": "fs"}
        fake_tmdb = mock.Mock()
        fake_tmdb.is_configured.return_value = True
        fake_tmdb.fetch_movie_ratings.return_value = ({16, 10751}, {"FR": ["TP"], "US": ["G"]})

        with (
            mock.patch.object(ratings, "JellyfinAdminClient", return_value=fake_jf),
            mock.patch.object(ratings, "TmdbClient", return_value=fake_tmdb),
        ):
            rc = ratings.main(["sync", "--source", "api", "--radarr-db", "", "--sonarr-db", ""])
            self.assertEqual(rc, 0)
            fake_jf.update_item_rating.assert_not_called()

            rc_prof = ratings.main(["profiles"])
            self.assertEqual(rc_prof, 0)
            fake_jf.create_user.assert_not_called()
            fake_jf.update_user_policy.assert_not_called()

            rc_adm = ratings.main(["set-user", "thomas", "kids-6", "--apply"])
            self.assertEqual(rc_adm, 2)
            fake_jf.update_user_policy.assert_not_called()

    def test_profiles_apply_sets_hidden_enabled_and_dry_run_validates_folders(self) -> None:
        fake_jf = mock.Mock()
        fake_jf.list_users.return_value = [
            {"Id": "u-k6", "Name": "template-kids-6", "Policy": {"IsAdministrator": False}}
        ]
        created_ids = iter(["u-k10", "u-t12"])
        fake_jf.create_user.side_effect = lambda name: {"Id": next(created_ids), "Name": name, "Policy": {}}
        fake_jf.get_library_folder_ids.return_value = {"movies": "fm", "shows": "fs"}

        with mock.patch.object(ratings, "JellyfinAdminClient", return_value=fake_jf):
            rc = ratings.main(["profiles", "--apply"])
            self.assertEqual(rc, 0)
            self.assertEqual(fake_jf.update_user_policy.call_count, 3)
            for call in fake_jf.update_user_policy.call_args_list:
                pol = call.args[1]
                self.assertTrue(pol["IsHidden"])
                self.assertFalse(pol["IsDisabled"])
                self.assertFalse(pol["IsAdministrator"])
                self.assertNotIn("Season", pol["BlockUnratedItems"])
                self.assertNotIn("Episode", pol["BlockUnratedItems"])

        # Dry-run must also fail if required folder 'shows' is missing.
        fake_jf_missing = mock.Mock()
        fake_jf_missing.list_users.return_value = []
        fake_jf_missing.get_library_folder_ids.return_value = {"movies": "fm"}
        with mock.patch.object(ratings, "JellyfinAdminClient", return_value=fake_jf_missing):
            with self.assertRaises(RuntimeError):
                ratings.main(["profiles"])
            fake_jf_missing.create_user.assert_not_called()

    def test_jfa_ini_parser_and_client_401_retry(self) -> None:
        import urllib.error

        with tempfile.TemporaryDirectory() as tmp:
            ini_path = Path(tmp) / "config.ini"
            ini_path.write_text(
                "[ui]\nport = 8056\nurl_base = /accounts\n\n[jellyfin]\nusername = 'admin'\npassword = \"secret\"\n",
                encoding="utf-8",
            )
            client = ratings.JfaGoAdminClient(base_url="http://127.0.0.1:8056/accounts", jfa_config_path=ini_path)
            self.assertEqual(client._cfg(), ("8056", "/accounts", "admin", "secret"))

            err_401 = urllib.error.HTTPError("http://127.0.0.1/accounts/profiles", 401, "Unauthorized", {}, None)
            err_401.close = mock.Mock()
            seen_urls: list[str] = []
            seen_payloads: list[object] = []

            def fake_http(url: str, *, method: str = "GET", headers=None, payload=None, timeout=15.0):
                seen_urls.append(f"{method} {url}")
                seen_payloads.append(payload)
                if url.endswith("/token/login"):
                    return {"token": "tok-new"}
                if headers and headers.get("Authorization") == "Bearer tok-old":
                    raise err_401
                return {"default_profile": "", "profiles": {}}

            client._token = "tok-old"
            with mock.patch.object(ratings, "_http_json", side_effect=fake_http):
                res = client.list_profiles()
                self.assertEqual(res, {"default_profile": "", "profiles": {}})
                client.get_raw_profile("Kids 6+")
                client.create_profile("Kids 6+", "u-k6", homescreen=False, jellyseerr=False)
            err_401.close.assert_called_once()
            self.assertIn("GET http://127.0.0.1:8056/accounts/profiles/raw/Kids%206%2B", seen_urls)
            self.assertEqual(
                seen_payloads[-1],
                {"name": "Kids 6+", "id": "u-k6", "homescreen": False},
            )

            # 404 on /profiles/raw returns None (jfa-go 0.6.0); 500 re-raises; both close HTTPError once.
            err_404 = urllib.error.HTTPError("http://127.0.0.1/accounts/profiles/raw/Kids%206%2B", 404, "Not Found", {}, None)
            err_404.close = mock.Mock()
            with mock.patch.object(ratings, "_http_json", side_effect=err_404):
                self.assertIsNone(client.get_raw_profile("Kids 6+"))
            err_404.close.assert_called_once()

            err_500 = urllib.error.HTTPError("http://127.0.0.1/accounts/profiles/raw/Kids%206%2B", 500, "Server Error", {}, None)
            err_500.close = mock.Mock()
            with mock.patch.object(ratings, "_http_json", side_effect=err_500):
                with self.assertRaises(urllib.error.HTTPError):
                    client.get_raw_profile("Kids 6+")
            err_500.close.assert_called_once()

            # create_profile raises RuntimeError on {"success": False}.
            with mock.patch.object(ratings, "_http_json", return_value={"success": False}):
                with self.assertRaises(RuntimeError):
                    client.create_profile("Kids 6+", "u-k6")

    def test_cmd_jfa_profiles_guards_and_apply(self) -> None:
        def make_template_users(
            *,
            disabled_k6: bool = False,
            all_folders_k6: bool = False,
            omit_t12: bool = False,
        ) -> list[dict[str, object]]:
            users = [
                {
                    "Id": "u-k6",
                    "Name": "template-kids-6",
                    "Policy": {
                        "MaxParentalRating": 6,
                        "IsDisabled": disabled_k6,
                        "IsAdministrator": False,
                        "EnableLiveTvAccess": False,
                        "EnableLiveTvManagement": False,
                        "EnableAllFolders": all_folders_k6,
                        "EnabledFolders": ["fm", "fs"],
                        "BlockUnratedItems": list(ratings.BLOCK_UNRATED_ALL),
                    },
                },
                {
                    "Id": "u-k10",
                    "Name": "template-kids-10",
                    "Policy": {
                        "MaxParentalRating": 10,
                        "IsDisabled": False,
                        "IsAdministrator": False,
                        "EnableLiveTvAccess": False,
                        "EnableLiveTvManagement": False,
                        "EnableAllFolders": False,
                        "EnabledFolders": ["fm", "fs"],
                        "BlockUnratedItems": list(ratings.BLOCK_UNRATED_ALL),
                    },
                },
            ]
            if not omit_t12:
                users.append(
                    {
                        "Id": "u-t12",
                        "Name": "template-teens-12",
                        "Policy": {
                            "MaxParentalRating": 12,
                            "IsDisabled": False,
                            "IsAdministrator": False,
                            "EnableLiveTvAccess": False,
                            "EnableLiveTvManagement": False,
                            "EnableAllFolders": False,
                            "EnabledFolders": ["fm", "fs"],
                            "BlockUnratedItems": list(ratings.BLOCK_UNRATED_ALL),
                        },
                    }
                )
            return users

        def make_jf(users: list[dict[str, object]], folders: dict[str, str] | None = None) -> mock.Mock:
            jf = mock.Mock()
            jf.list_users.return_value = users
            jf.get_library_folder_ids.return_value = (
                {"movies": "fm", "shows": "fs"} if folders is None else folders
            )
            return jf

        summary_ok = {
            "default_profile": "Adult",
            "profiles": {
                "Kids 6+": {"fromUser": "template-kids-6", "admin": False, "libraries": "2"},
                "Kids 10+": {"fromUser": "template-kids-10", "admin": False, "libraries": "2"},
                "Teens 12+": {"fromUser": "template-teens-12", "admin": False, "libraries": "2"},
            },
        }
        raw_by_name = {
            "Kids 6+": {
                "name": "Kids 6+",
                "policy": {
                    "MaxParentalRating": 6,
                    "IsDisabled": False,
                    "IsAdministrator": False,
                    "EnableLiveTvAccess": False,
                    "EnableLiveTvManagement": False,
                    "EnableAllFolders": False,
                    "EnabledFolders": ["fm", "fs"],
                    "BlockUnratedItems": list(ratings.BLOCK_UNRATED_ALL),
                },
            },
            "Kids 10+": {
                "name": "Kids 10+",
                "policy": {
                    "MaxParentalRating": 10,
                    "IsDisabled": False,
                    "IsAdministrator": False,
                    "EnableLiveTvAccess": False,
                    "EnableLiveTvManagement": False,
                    "EnableAllFolders": False,
                    "EnabledFolders": ["fm", "fs"],
                    "BlockUnratedItems": list(ratings.BLOCK_UNRATED_ALL),
                },
            },
            "Teens 12+": {
                "name": "Teens 12+",
                "policy": {
                    "MaxParentalRating": 12,
                    "IsDisabled": False,
                    "IsAdministrator": False,
                    "EnableLiveTvAccess": False,
                    "EnableLiveTvManagement": False,
                    "EnableAllFolders": False,
                    "EnabledFolders": ["fm", "fs"],
                    "BlockUnratedItems": list(ratings.BLOCK_UNRATED_ALL),
                },
            },
        }

        # 1. Missing template user refused.
        jfa_miss = mock.Mock()
        with (
            mock.patch.object(ratings, "JellyfinAdminClient", return_value=make_jf(make_template_users(omit_t12=True))),
            mock.patch.object(ratings, "JfaGoAdminClient", return_value=jfa_miss),
        ):
            self.assertEqual(ratings.main(["jfa-profiles", "--apply"]), 1)
            jfa_miss.create_profile.assert_not_called()

        # 2. Misconfigured template users refused (IsDisabled, EnableAllFolders, missing folder).
        for jf_bad in (
            make_jf(make_template_users(disabled_k6=True)),
            make_jf(make_template_users(all_folders_k6=True)),
        ):
            jfa_dis = mock.Mock()
            with (
                mock.patch.object(ratings, "JellyfinAdminClient", return_value=jf_bad),
                mock.patch.object(ratings, "JfaGoAdminClient", return_value=jfa_dis),
            ):
                self.assertEqual(ratings.main(["jfa-profiles", "--apply"]), 1)
                jfa_dis.create_profile.assert_not_called()

        with (
            mock.patch.object(ratings, "JellyfinAdminClient", return_value=make_jf(make_template_users(), folders={"movies": "fm"})),
            mock.patch.object(ratings, "JfaGoAdminClient", return_value=mock.Mock()),
        ):
            with self.assertRaises(RuntimeError):
                ratings.main(["jfa-profiles", "--apply"])

        jf_ok = make_jf(make_template_users())

        # 3. Default profile overwrite refused without --allow-default.
        jfa_def = mock.Mock()
        jfa_def.list_profiles.return_value = {"default_profile": "Kids 6+", "profiles": {"Kids 6+": {}}}
        with (
            mock.patch.object(ratings, "JellyfinAdminClient", return_value=jf_ok),
            mock.patch.object(ratings, "JfaGoAdminClient", return_value=jfa_def),
        ):
            self.assertEqual(ratings.main(["jfa-profiles", "--apply"]), 2)
            jfa_def.create_profile.assert_not_called()

        # 4. Dry-run never mutates.
        jfa_dry = mock.Mock()
        jfa_dry.list_profiles.return_value = {"default_profile": "Adult", "profiles": {"Kids 6+": {}}}
        with (
            mock.patch.object(ratings, "JellyfinAdminClient", return_value=jf_ok),
            mock.patch.object(ratings, "JfaGoAdminClient", return_value=jfa_dry),
        ):
            self.assertEqual(ratings.main(["jfa-profiles"]), 0)
            jfa_dry.create_profile.assert_not_called()

        # 5. Apply when /profiles/raw succeeds (jfa-go >= 0.7): atomic upsert + summary & raw verification.
        jfa_app = mock.Mock()
        jfa_app.list_profiles.side_effect = [
            {"default_profile": "Adult", "profiles": {"Kids 6+": {}}},
            summary_ok,
            summary_ok,
            summary_ok,
        ]
        jfa_app.get_raw_profile.side_effect = lambda name: raw_by_name[name]
        with (
            mock.patch.object(ratings, "JellyfinAdminClient", return_value=jf_ok),
            mock.patch.object(ratings, "JfaGoAdminClient", return_value=jfa_app),
        ):
            self.assertEqual(ratings.main(["jfa-profiles", "--apply"]), 0)
            self.assertEqual(
                jfa_app.create_profile.call_args_list,
                [
                    mock.call("Kids 6+", "u-k6", homescreen=False, jellyseerr=False),
                    mock.call("Kids 10+", "u-k10", homescreen=False, jellyseerr=False),
                    mock.call("Teens 12+", "u-t12", homescreen=False, jellyseerr=False),
                ],
            )
            self.assertEqual(jfa_app.get_raw_profile.call_count, 3)

        # Raw policy mismatch fails loudly (IsDisabled=True and EnableAllFolders=True).
        for bad_raw_pol in (
            {
                "MaxParentalRating": 6,
                "IsDisabled": True,
                "EnableAllFolders": False,
                "EnabledFolders": ["fm", "fs"],
                "BlockUnratedItems": ["Movie"],
            },
            {
                "MaxParentalRating": 6,
                "IsDisabled": False,
                "EnableAllFolders": True,
                "EnabledFolders": ["fm", "fs"],
                "BlockUnratedItems": ["Movie"],
            },
        ):
            jfa_bad = mock.Mock()
            jfa_bad.list_profiles.side_effect = [
                {"default_profile": "Adult", "profiles": {}},
                summary_ok,
            ]
            jfa_bad.get_raw_profile.return_value = {"name": "Kids 6+", "policy": bad_raw_pol}
            with (
                mock.patch.object(ratings, "JellyfinAdminClient", return_value=jf_ok),
                mock.patch.object(ratings, "JfaGoAdminClient", return_value=jfa_bad),
            ):
                self.assertEqual(ratings.main(["jfa-profiles", "--apply"]), 1)

        # 6. Apply when /profiles/raw returns None (jfa-go 0.6.0 HTTP 404): summary verification succeeds.
        jfa_v06 = mock.Mock()
        jfa_v06.list_profiles.side_effect = [
            {"default_profile": "Adult", "profiles": {"Kids 6+": {}}},
            summary_ok,
            summary_ok,
            summary_ok,
        ]
        jfa_v06.get_raw_profile.return_value = None
        with (
            mock.patch.object(ratings, "JellyfinAdminClient", return_value=jf_ok),
            mock.patch.object(ratings, "JfaGoAdminClient", return_value=jfa_v06),
        ):
            self.assertEqual(ratings.main(["jfa-profiles", "--apply"]), 0)
            self.assertEqual(jfa_v06.create_profile.call_count, 3)

        # Summary verification mismatch fails loudly.
        for bad_entry in (
            {"fromUser": "template-kids-6", "admin": False, "libraries": "All"},
            {"fromUser": "thomas", "admin": False, "libraries": "2"},
            {"fromUser": "template-kids-6", "admin": True, "libraries": "2"},
        ):
            jfa_sum_bad = mock.Mock()
            jfa_sum_bad.list_profiles.side_effect = [
                {"default_profile": "Adult", "profiles": {}},
                {"default_profile": "Adult", "profiles": {"Kids 6+": bad_entry}},
            ]
            with (
                mock.patch.object(ratings, "JellyfinAdminClient", return_value=jf_ok),
                mock.patch.object(ratings, "JfaGoAdminClient", return_value=jfa_sum_bad),
            ):
                self.assertEqual(ratings.main(["jfa-profiles", "--apply"]), 1)


if __name__ == "__main__":
    unittest.main()
