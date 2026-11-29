import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from marketing_rules import classify
from steam_marketing import extract_links, parse_followers, collect_one, Client


class ScreeningTests(unittest.TestCase):
    def test_affirmative_promotional_scope(self):
        for text in ["AI was used to create promotional materials for the game's Steam page.",
                     "Some 2D graphics on store page", "Capsule images are AI-generated.",
                     "No AI in the game. AI was used for marketing materials.",
                     "AI is used only for promotional art, not inside the game."]:
            self.assertEqual(classify(text)["selection_status"], "included", text)

    def test_negation_does_not_leak_into_selected(self):
        for text in ["This game does not contain any AI-generated assets in its visuals, store page, or marketing materials.",
                     "AI is not used for marketing.",
                     "We use AI for localization. Marketing materials are entirely human created."]:
            self.assertNotEqual(classify(text)["selection_status"], "included", text)

    def test_conditional_and_removed_use_need_review(self):
        for text in ["We may use AI for marketing.", "AI marketing assets were removed.",
                     "We previously used AI for store page art."]:
            self.assertEqual(classify(text)["selection_status"], "review")

    def test_other_ai_use_and_missing(self):
        self.assertEqual(classify("AI is used for translations.")["selection_status"], "not_candidate")
        self.assertEqual(classify("")["selection_status"], "missing")


class ExtractionTests(unittest.TestCase):
    def test_links_use_game_scope_unwrap_steam_and_ignore_footer(self):
        page = '''<div class="details_block"><a class="linkbar" href="https://steamcommunity.com/linkfilter/?u=https%3A%2F%2Fdiscord.gg%2Fgame">Discord</a>
        <a class="linkbar" href="https://bsky.app/profile/game.example">Bluesky</a></div>
        <div id="game_area_description"><a href="https://www.tiktok.com/@game">TikTok</a></div>
        <footer><a href="https://twitter.com/Steam">Twitter</a></footer>'''
        links, _ = extract_links(page, {"website": "https://game.example", "detailed_description": '<a href="https://instagram.com/game">Instagram</a>'})
        self.assertEqual(links["discord"], ["https://discord.gg/game"])
        self.assertEqual(links["x"], [])
        self.assertEqual(links["website"], ["https://game.example"])
        self.assertEqual(links["tiktok"], ["https://www.tiktok.com/@game"])
        self.assertEqual(links["instagram"], ["https://instagram.com/game"])

    def test_followers_root_count_not_stale_nested_count_and_zero_valid(self):
        result = parse_followers('<memberList><groupDetails><memberCount>8</memberCount></groupDetails><memberCount>10</memberCount></memberList>')
        self.assertEqual(result["steam_followers"], 10)
        self.assertTrue(result["steam_followers_count_disagreement"])
        self.assertEqual(parse_followers('<memberList><memberCount>0</memberCount></memberList>')["steam_followers"], 0)
        with self.assertRaises(ValueError):
            parse_followers('<memberList><groupDetails><memberCount>8</memberCount></groupDetails></memberList>')

    def test_collection_failure_is_missing_not_zero(self):
        class Unavailable:
            def get(self, *a, **k):
                raise RuntimeError("HTTP_403")
        result = collect_one({"appid": 1, "name": "test"}, Unavailable(), "ro")
        self.assertIsNone(result["steam_followers"])
        self.assertIsNone(result["discord_found"])
        self.assertEqual(result["followers_status"], "error")


if __name__ == "__main__":
    unittest.main()
