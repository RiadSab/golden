import unittest

from agent.validate import (
    SLUG_RE,
    Extraction,
    evidence,
    is_grounded,
    is_written,
    normalize_region,
    normalize_team,
    slugify,
    validate,
)


def check(app="Inventaire", region="Sweden Central", team="golden", **kw):
    return validate(Extraction(app, region, team), location="swedencentral", team_name="golden", **kw)


class SlugTests(unittest.TestCase):
    def test_cases(self):
        cases = {
            "Inventaire": "inventaire",
            "Inventaire Magasin Été": "inventaire-magasin-ete",
            "Inventaire Cœur de Ville": "inventaire-coeur-de-ville",
            "  API__Stock!! ": "api-stock",
            "42stock": "app-42stock",
            "ab": "app-ab",
            "app; rm -rf /": "app-rm-rf",
            "!!!": "",
            "": "",
            None: "",
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(slugify(name), expected)

    def test_slug_never_ends_with_hyphen_after_truncation(self):
        self.assertFalse(slugify("a" * 29 + " b").endswith("-"))

    def test_long_names_with_same_prefix_do_not_collide(self):
        nord = slugify("Application de gestion des stocks magasin nord")
        sud = slugify("Application de gestion des stocks magasin sud")
        self.assertNotEqual(nord, sud)
        for s in (nord, sud, slugify("x" * 50)):
            self.assertLessEqual(len(s), 30)
            self.assertRegex(s, SLUG_RE)


class RegionTests(unittest.TestCase):
    def test_aliases_map_to_canonical(self):
        for raw in (
            "Sweden Central",
            "swedencentral",
            "SWEDEN-CENTRAL",
            "Suède",
            "Suède Central",
            "suede centre",
            "Suède Centrale",
            "Central Sweden",
            "Stockholm",
            "Sweden",
        ):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_region(raw), "swedencentral")
        self.assertEqual(normalize_region("France Central"), "francecentral")
        self.assertEqual(normalize_region("France Centrale"), "francecentral")
        self.assertEqual(normalize_region("Malmø"), "swedensouth")
        self.assertEqual(normalize_region("Europe de l'Ouest"), "westeurope")
        self.assertIsNone(normalize_region("Mars"))
        self.assertIsNone(normalize_region(None))


class GroundingTests(unittest.TestCase):
    def test_value_must_be_written_in_the_text(self):
        text = "Merci de déployer Inventaire en Suède Central pour l'équipe golden."
        self.assertTrue(is_grounded("Suède Central", text))
        self.assertTrue(is_grounded("suede-central", text))
        self.assertTrue(is_grounded("golden", text))
        self.assertFalse(is_grounded("Sweden Central", text))  # translated, not written
        self.assertFalse(is_grounded("West Europe", text))
        self.assertFalse(is_grounded("", text))
        self.assertFalse(is_grounded("---", text))

    def test_written_needs_the_whole_value_as_words(self):
        text = "Merci de déployer l'application Inventaire-Test. Il faut un stockage de 10 Go."
        self.assertTrue(is_written("Inventaire Test", text))
        self.assertTrue(is_written("inventaire-test", text))
        self.assertTrue(is_grounded("Stock", text))  # inside "stockage": enough for grounding
        self.assertFalse(is_written("Stock", text))
        self.assertFalse(is_written("Test Inventaire", text))  # words out of order
        self.assertFalse(is_written("", text))
        self.assertFalse(is_written(None, text))
        self.assertFalse(is_written("---", text))


class TeamTests(unittest.TestCase):
    def test_normalize(self):
        for raw in (
            "golden",
            "Golden",
            "équipe golden",
            "Équipe-Golden",
            "team golden",
            "l'équipe golden",
            "pour l'équipe golden",
            "de l'équipe golden",
            "projet equipe-golden",
        ):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_team(raw), "golden")
        self.assertEqual(normalize_team("equipe silver"), "silver")


class ValidateTests(unittest.TestCase):
    def test_complete_ticket_is_accepted(self):
        result = check(app="Inventaire Magasin")
        self.assertTrue(result.ok)
        self.assertEqual(result.request.app_slug, "inventaire-magasin")
        self.assertEqual(result.request.location, "swedencentral")

    def codes(self, result):
        return sorted(f"{p.field}:{p.code}" for p in result.problems)

    def test_each_missing_field_is_reported(self):
        self.assertEqual(self.codes(check(app=None)), ["app_name:missing"])
        self.assertEqual(self.codes(check(region=None)), ["region:missing"])
        self.assertEqual(self.codes(check(team=None)), ["team:missing"])
        self.assertEqual(self.codes(check(None, None, None)), ["app_name:missing", "region:missing", "team:missing"])

    def test_team_optional_when_configured(self):
        self.assertTrue(check(team=None, require_team=False).ok)

    def test_wrong_region_is_refused_with_the_allowed_one(self):
        result = check(region="West Europe")
        self.assertEqual(self.codes(result), ["region:not_allowed"])
        self.assertIn("swedencentral", result.problems[0].message)

    def test_unknown_region(self):
        self.assertEqual(self.codes(check(region="Atlantis")), ["region:unknown"])

    def test_other_team(self):
        self.assertEqual(self.codes(check(team="équipe silver")), ["team:mismatch"])

    def test_unusable_name(self):
        self.assertEqual(self.codes(check(app="!!!")), ["app_name:invalid"])

    def test_messages_are_html_escaped(self):
        result = check(app="<script>alert(1)</script>", region="<img src=x onerror=alert(1)>")
        text = " ".join(p.message for p in result.problems)
        self.assertNotIn("<img", text)
        self.assertIn("&lt;img", text)


if __name__ == "__main__":
    unittest.main()


class EvidenceTests(unittest.TestCase):
    TEXT = (
        "Titre : Déploiement\n\nBonjour,\nMerci de déployer l'application Inventaire Test.\n"
        "Équipe : golden\n\nCommentaire 1 : Région : Sweden Central"
    )

    def test_line_and_part_of_the_ticket(self):
        self.assertEqual(evidence("Sweden Central", self.TEXT), "« Région : Sweden Central » (commentaire 1)")
        self.assertEqual(
            evidence("Inventaire Test", self.TEXT), "« Merci de déployer l'application Inventaire Test. » (description)"
        )
        self.assertEqual(evidence("Déploiement", self.TEXT), "« Déploiement » (titre)")

    def test_not_on_one_line(self):
        self.assertIsNone(evidence("golden Sweden", self.TEXT))
        self.assertIsNone(evidence(None, self.TEXT))

    def test_long_line_is_cut_around_the_value(self):
        line = "x " * 80 + "Inventaire Magasin" + " y" * 80
        found = evidence("Inventaire Magasin", line)
        self.assertIn("Inventaire Magasin", found)
        self.assertLess(len(found), 120)
