import unittest

from agent import messages
from agent.ticket import AGENT_MARK, MAX_TEXT, QUOTE_ONLY, Comment, Ticket, html_to_text, redact_personal


def ticket(tags="", **fields):
    return Ticket.from_api(
        {
            "id": 7,
            "rev": 3,
            "fields": {
                "System.WorkItemType": "Issue",
                "System.State": "New",
                "System.Title": "Déployer",
                "System.Description": "<div>Application : Inventaire</div>",
                "System.Tags": tags,
                "System.CommentCount": 0,
                "System.CreatedBy": {"displayName": "Jean Dupont", "uniqueName": "jean@example.com"},
                **fields,
            },
        }
    )


class HtmlTests(unittest.TestCase):
    def test_html_to_text(self):
        self.assertEqual(html_to_text("<div>A&nbsp;:&nbsp;b</div><div>c<br>d</div>"), "A : b\n\nc\nd")
        self.assertEqual(html_to_text("l&#39;équipe &amp; co"), "l'équipe & co")
        self.assertEqual(html_to_text(None), "")


class TagTests(unittest.TestCase):
    def test_state_and_metadata_from_tags(self):
        t = ticket("client; agent:deploying; agent:run-42; agent:app-inventaire; agent:attempt-2")
        self.assertEqual(t.agent_state, "deploying")
        self.assertEqual((t.run_id, t.app_slug, t.attempt), (42, "inventaire", 2))

    def test_with_agent_tags_keeps_foreign_tags(self):
        t = ticket("client; agent:deploying; agent:run-42; agent:app-inventaire")
        self.assertEqual(
            t.with_agent_tags("deployed"), ["client", "agent:deployed", "agent:app-inventaire", "agent:run-42"]
        )
        self.assertEqual(t.with_agent_tags("waiting-info", app=None, run=None), ["client", "agent:waiting-info"])

    def test_unknown_agent_tag_is_not_a_state(self):
        self.assertIsNone(ticket("agent:whatever").agent_state)

    def test_cleanup_reason_only_lives_while_the_app_is_being_destroyed(self):
        t = ticket("agent:deploying; agent:app-inventaire; agent:run-42")
        tags = t.with_agent_tags("decommissioning", run=None, reason="failed")
        self.assertIn("agent:reason-failed", tags)
        t.tags = tags
        self.assertEqual(t.cleanup_reason, "failed")
        self.assertIn("agent:reason-failed", t.with_agent_tags("cleanup-failed"))
        self.assertEqual(t.with_agent_tags("failed"), ["agent:failed", "agent:app-inventaire"])
        self.assertIsNone(ticket("agent:reason-whatever").cleanup_reason)


class ContentTests(unittest.TestCase):
    def test_quote_only_reply_never_feeds_our_own_words_to_the_extractor(self):
        # Our question names the allowed region; quoting it is not answering it.
        question = "La région Azure n'est pas indiquée (région disponible : Sweden Central (swedencentral))."
        t = ticket()
        t.comments = [Comment(1, f"> {question}", "", by_agent_identity=False)]
        text = t.extraction_text()
        self.assertNotIn("Sweden Central", text)
        self.assertIn(f"Commentaire 1 : {QUOTE_ONLY}", text)
        before = ticket()
        before.comments = []
        self.assertNotEqual(t.fingerprint(), before.fingerprint(), "the reply still counts as new content")

    def test_extraction_text_is_minimal(self):
        t = ticket(**{"Custom.Region": "Sweden Central"})
        t.comments = [Comment(1, "Équipe : golden", "")]
        text = t.extraction_text()
        self.assertIn("Application : Inventaire", text)
        self.assertIn("Region : Sweden Central", text)
        self.assertIn("Commentaire 1 : Équipe : golden", text)
        self.assertNotIn("Jean", text)  # no personal data sent to the LLM
        self.assertNotIn("example.com", text)

    def test_agent_comments_do_not_change_the_fingerprint(self):
        t = ticket()
        t.comments = []
        before = t.fingerprint()
        t.comments.append(Comment(1, html_to_text(messages.decommissioned("x")), ""))
        t.comments.append(Comment(2, html_to_text(messages.urls("http://1.2.3.4", "http://1.2.3.4:8000")), ""))
        self.assertEqual(t.fingerprint(), before)
        t.comments.append(Comment(3, "Région : Sweden Central", ""))
        self.assertNotEqual(t.fingerprint(), before)

    def _questioned(self):
        t = ticket()
        t.comments = []
        ref = t.fingerprint()
        html = messages.missing_info(messages.Extraction("Inventaire", None, "golden"), [], ref)
        t.comments.append(Comment(1, html_to_text(html), ""))
        return t

    def test_earlier_understanding_reads_the_latest_question(self):
        t = self._questioned()
        t.comments.append(Comment(2, "Région : Sweden Central", "", by_agent_identity=False))
        earlier = t.earlier_understanding()
        self.assertEqual(earlier.values, {"app_name": "Inventaire", "team": "golden"})
        self.assertEqual([c.id for c in earlier.later_comments], [2])

    def test_earlier_understanding_is_none_once_the_answered_text_changed(self):
        t = self._questioned()
        t.fields["System.Description"] = "<div>Application : Paie</div>"
        self.assertIsNone(t.earlier_understanding())
        self.assertIsNone(ticket().earlier_understanding())  # no question at all

    def test_not_found_in_the_latest_question_hides_older_values(self):
        t = self._questioned()
        human = Comment(2, "Oubliez ce nom.", "", by_agent_identity=False)
        t.comments.append(human)
        html = messages.missing_info(messages.Extraction(None, None, "golden"), [], t.fingerprint())
        t.comments.append(Comment(3, html_to_text(html), ""))
        self.assertEqual(t.earlier_understanding().values, {"team": "golden"})

    def test_reference_and_urls_are_read_back_from_our_comments(self):
        t = ticket()
        t.comments = [
            Comment(1, html_to_text(f"Bonjour<i>{AGENT_MARK} message · réf. 0123456789ab</i>"), ""),
            Comment(2, html_to_text(messages.urls("http://1.2.3.4", "http://1.2.3.4:8000")), ""),
        ]
        self.assertEqual(t.last_agent_fingerprint(), "0123456789ab")
        self.assertEqual(t.published_urls(), ("http://1.2.3.4", "http://1.2.3.4:8000"))

    def test_reference_is_the_footer_one_even_when_the_body_quotes_another(self):
        t = ticket()
        t.comments = [
            Comment(
                1,
                html_to_text(
                    "Équipe : « …de l'équipe golden · réf. 979bab98cd1f. Un humain… »"
                    f"<i>{AGENT_MARK} message · réf. 2ec50f4d666a</i>"
                ),
                "",
            )
        ]
        self.assertEqual(t.last_agent_fingerprint(), "2ec50f4d666a")

    def test_human_reply_quoting_agent_is_not_ignored_and_quote_is_stripped(self):
        agent_html = messages.missing_info(messages.Extraction("Inventaire", None, "golden"), [], "0123456789ab")
        top_quoted = Comment.from_api(
            {"id": 2, "text": f"<blockquote>{agent_html}</blockquote><div>Région : Sweden Central</div>"}
        )
        bottom_quoted = Comment.from_api(
            {"id": 3, "text": f"Région : Sweden Central\n\n> {AGENT_MARK} Message automatique · réf. 0123456789ab"}
        )
        self.assertFalse(top_quoted.is_agent)
        self.assertFalse(bottom_quoted.is_agent)

        t = ticket()
        t.comments = [Comment.from_api({"id": 1, "text": agent_html}), bottom_quoted]
        extracted = t.extraction_text()
        self.assertIn("Région : Sweden Central", extracted)
        self.assertNotIn(AGENT_MARK, extracted)

    def test_markdown_comment_preserves_angle_brackets(self):
        c = Comment.from_api({"id": 1, "format": "markdown", "text": "Application : <inventaire-rh>"})
        self.assertIn("<inventaire-rh>", c.text)

    def test_only_the_agent_identity_can_author_agent_comments(self):
        agent, human = "AGENT-ID", "human-id"

        def is_agent(text, author=None):
            data = {"text": text, "createdBy": {"id": author}} if author else {"text": text}
            return Comment.from_api(data, agent_ids={agent}).is_agent

        url_block = messages.urls("http://1.2.3.4", "http://1.2.3.4:8000")
        signed = f"Bonjour<i>{AGENT_MARK} message · réf. 0123456789ab</i>"
        for text in (url_block, signed):
            self.assertTrue(is_agent(text, "agent-id"))  # ids compare case-insensitively
            self.assertFalse(is_agent(text, human))
            self.assertFalse(is_agent(text))
        # Someone typing by hand with the agent's account, without our mark, is a human.
        self.assertFalse(is_agent("Région : X", agent))

    def test_any_configured_agent_identity_is_accepted(self):
        signed = f"Bonjour<i>{AGENT_MARK} message</i>"
        ids = {"pat-of-member-a", "pat-of-member-b"}
        for author in ids:
            self.assertTrue(Comment.from_api({"text": signed, "createdBy": {"id": author}}, agent_ids=ids).is_agent)
        self.assertFalse(Comment.from_api({"text": signed, "createdBy": {"id": "other"}}, agent_ids=ids).is_agent)

    def test_after_tag_lives_only_while_a_run_is_being_queued(self):
        t = ticket(tags="agent:deployed; agent:app-x; agent:run-100; agent:attempt-1")
        tags = t.with_agent_tags("deploying", run=None, attempt=2, after=100)
        self.assertIn("agent:after-100", tags)
        t.tags = tags
        self.assertEqual(t.run_floor, 100)
        self.assertNotIn("agent:after-100", t.with_agent_tags("deploying", run=101))
        self.assertNotIn("agent:after-100", t.with_agent_tags("failed"))
        self.assertIn("agent:after-100", t.with_agent_tags("deploying", attempt=2))

    def test_long_ticket_keeps_latest_comment_and_fingerprint_sees_it(self):
        t = ticket(**{"System.Description": "<p>" + "contexte " * 1000 + "</p>"})
        t.comments = []
        before = t.fingerprint()
        t.comments = [Comment(1, "Région : Sweden Central", "", by_agent_identity=False)]
        self.assertNotEqual(t.fingerprint(), before)
        text = t.extraction_text()
        self.assertLessEqual(len(text), MAX_TEXT)
        self.assertTrue(text.startswith("Titre : Déployer"))
        self.assertTrue(text.endswith("Commentaire 1 : Région : Sweden Central"))


if __name__ == "__main__":
    unittest.main()


class RedactionTests(unittest.TestCase):
    def test_contact_details_are_removed(self):
        text = (
            "Contact : jean.dupont+test@exemple.fr, tél. 06 12 34 56 78 ou +33 6 12 34 56 78, "
            "UK +44 20 7946 0958. Application : Inventaire. VM 20.240.241.47, version 1.0.0, ticket 177."
        )
        clean = redact_personal(text)
        for secret in ("jean.dupont", "06 12 34 56 78", "+33 6 12", "+44 20 7946"):
            self.assertNotIn(secret, clean)
        for kept in ("Application : Inventaire", "20.240.241.47", "1.0.0", "177"):
            self.assertIn(kept, clean)
