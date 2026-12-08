"""Documents de l'école (page « Documents » de myges.fr) : client web, CLI, MCP et alertes."""

from __future__ import annotations

import copy
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from typer.testing import CliRunner

from conftest import fixture, mock_api
from myges.cli import app
from myges.watch import Change, diff, documents_section, stabilize
from myges.web import (
    MyGESWeb,
    SchoolDocument,
    WebError,
    document_periods,
    school_certificates,
    school_documents,
)
from test_web import LOGIN_PAGE

PARIS = ZoneInfo("Europe/Paris")
DL = "https://ges-dl.kordis.fr/private/"
SELECT = "documentForm:j_idt199:periodSelect"
TABLE = "documentForm:annualDocWidget:yearDocumentsTable"
DOCS_CAS = (
    "https://ges-cas.kordis.fr/login?service=https%3A%2F%2Fmyges.fr%2Fj_spring_cas_security_check"
)
DL_CAS = "https://ges-cas.kordis.fr/login?service=https%3A%2F%2Fges-dl.kordis.fr%2Fj_spring_cas_security_check"

Doc = tuple[str, str, str, str]  # (catégorie, date affichée, intitulé, jeton)

CURRENT: list[Doc] = [
    ("CALENDRIERS", "04/09/2026 13h34", "Calendrier synoptique 2026-2027", "tokCal"),
    ("PARTIELS", "04/12/2026 14h31", "Dispatch examen anglais 11/12 (infra)", "tokAng"),
    ("INFORMATIONS GENERALES", "08/10/2026 15h24", "Règlement intérieur 26-27", "tokReg"),
]
OLDER: list[Doc] = [("STAGES", "01/03/2026 10h00", "Convention de stage", "tokSta")]
PERIODS = [
    ("3316984", "2026-2027 - ESGI - BCH_SE3_000_ALT  - Semestre 1"),
    ("3270053", "2025-2026 - ESGI - BCH_SE2_000_ALT  - Semestre 3"),
]


def _rows(docs: list[Doc]) -> str:
    out = []
    for ri, (cat, when, title, token) in enumerate(docs):
        out.append(
            f'<tr data-ri="{ri}" class="ui-widget-content" role="row"><td role="gridcell" '
            f'class="mg_inherit_bg">\n<span style="font-weight: bold" class="mg_inherit_color">'
            f'{cat}</span></td><td role="gridcell" style="width: 115px"><span style="font-style:'
            f'italic;">{when}</span></td><td role="gridcell"><a href="{DL}{token}">{title}</a>'
            f'</td><td role="gridcell" style="width:10px;"><a href="{DL}{token}">\n<img src="/'
            'public/images/icons/download-icon_16x16_blue.png" alt="download" /></a></td></tr>'
            '<tr class="ui-datatable-summaryrow ui-widget-header"><td colspan="4"> </td></tr>'
        )
    return "".join(out)


def _table(docs: list[Doc]) -> str:
    return (
        f'<div id="{TABLE}" class="ui-datatable"><table><thead></thead><tbody id="{TABLE}_data" '
        f'class="ui-datatable-data ui-widget-content">{_rows(docs)}</tbody></table></div>'
    )


def _page(view: str, docs: list[Doc]) -> str:
    options = "".join(
        f'<option value="{v}"{" selected=" + chr(34) + "selected" + chr(34) if i == 0 else ""}>'
        f"{label}</option>"
        for i, (v, label) in enumerate(PERIODS)
    )
    return f"""<html><body>
<a id="userinfo:photo" href="{DL}tokPhoto"><img/></a>
<form id="documentForm" name="documentForm" method="post" action="/common/student-documents">
<a href="/documents/student/2024/school-certificate-view/pdf" style="font-weight:bold;">
  Télécharger mon certificat de scolarité 2024-2025
</a>
<select id="{SELECT}_input" name="{SELECT}_input" onchange="PrimeFaces.ab({{s:'{SELECT}'}});">
{options}</select>
{_table(docs)}
<input type="hidden" name="javax.faces.ViewState" id="javax.faces.ViewState" value="{view}" />
</form></body></html>"""


class FakeDocsSite:
    """CAS, page Documents (deux périodes) et fichiers ges-dl derrière le même CAS."""

    def __init__(self, docs: list[Doc] | None = None) -> None:
        self.docs = list(CURRENT if docs is None else docs)
        self.logged_in = False
        self.dl_session = False
        self.logins = 0
        self.view = 0
        self.ajax: list[dict[str, str]] = []

    def install(self, router: respx.MockRouter) -> None:
        router.get(url__regex=r"https://ges-cas\.kordis\.fr/login.*").mock(
            side_effect=self.cas_page
        )
        router.post(url__regex=r"https://ges-cas\.kordis\.fr/login.*").mock(side_effect=self.cas)
        router.get("https://myges.fr/student/home").mock(
            return_value=httpx.Response(200, text="<html>accueil</html>")
        )
        router.get("https://myges.fr/common/student-documents").mock(side_effect=self.page)
        router.post("https://myges.fr/common/student-documents").mock(side_effect=self.jsf)
        router.get(url__regex=r"https://ges-dl\.kordis\.fr/private/.*").mock(side_effect=self.file)
        router.get(url__regex=r"https://ges-dl\.kordis\.fr/j_spring_cas_security_check.*").mock(
            side_effect=self.ticket
        )
        router.get("https://myges.fr/documents/student/2024/school-certificate-view/pdf").mock(
            side_effect=lambda r: httpx.Response(
                200, content=b"%PDF certificat", headers={"content-type": "application/pdf"}
            )
        )

    def cas_page(self, request: httpx.Request) -> httpx.Response:
        if self.logged_in and "ges-dl" in str(request.url):  # SSO : ticket sans formulaire
            return httpx.Response(302, headers={"location": self._ticket_url()})
        # Le formulaire renvoie au service demandé (myges.fr ou ges-dl), comme le vrai CAS.
        service = str(request.url).split("service=", 1)[-1]
        return httpx.Response(200, text=LOGIN_PAGE.replace(DOCS_CAS.split("service=")[1], service))

    def cas(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if form.get("password") != "secret":
            return httpx.Response(
                200, text=LOGIN_PAGE.replace("<form", "Identifiants invalides<form")
            )
        self.logged_in = True
        self.logins += 1
        if "ges-dl" in str(request.url):
            return httpx.Response(302, headers={"location": self._ticket_url()})
        return httpx.Response(302, headers={"location": "https://myges.fr/student/home"})

    @staticmethod
    def _ticket_url() -> str:
        return "https://ges-dl.kordis.fr/j_spring_cas_security_check?ticket=ST-1"

    def ticket(self, request: httpx.Request) -> httpx.Response:
        self.dl_session = True
        return httpx.Response(302, headers={"location": f"{DL}{self.wanted}"})

    def page(self, request: httpx.Request) -> httpx.Response:
        if not self.logged_in:
            return httpx.Response(302, headers={"location": DOCS_CAS})
        self.view += 1
        return httpx.Response(200, text=_page(f"v{self.view}", self.docs))

    def jsf(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Faces-Request"] == "partial/ajax"
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        assert form["javax.faces.ViewState"] == f"v{self.view}"
        assert form["javax.faces.source"] == SELECT
        assert form["javax.faces.partial.render"] == TABLE
        assert form["documentForm"] == "documentForm"
        self.ajax.append(form)
        docs = OLDER if form[f"{SELECT}_input"] == "3270053" else self.docs
        body = f'<update id="{TABLE}"><![CDATA[{_table(docs)}]]></update>'
        return httpx.Response(
            200,
            text=f"<?xml version='1.0'?><partial-response><changes>{body}"
            '<update id="j_id1:javax.faces.ViewState:0"><![CDATA[v9]]></update>'
            "</changes></partial-response>",
            headers={"content-type": "text/xml"},
        )

    wanted = ""

    def file(self, request: httpx.Request) -> httpx.Response:
        token = str(request.url).rsplit("/", 1)[-1]
        if not self.dl_session:
            self.wanted = token
            return httpx.Response(302, headers={"location": DL_CAS})
        title = next((t for _, _, t, k in self.docs + OLDER if k == token), token)
        return httpx.Response(
            200,
            content=f"%PDF {token}".encode(),
            headers=[
                (b"content-type", b"application/pdf"),
                # Nom en UTF-8 brut, comme le vrai serveur.
                (b"content-disposition", f'attachment; filename="{title}.pdf"'.encode()),
            ],
        )


@pytest.fixture
def site() -> Any:
    fake = FakeDocsSite()
    with respx.mock(assert_all_called=False) as router:
        fake.install(router)
        yield fake


# ---------------------------------------------------------------- Lecture de la page


def test_parse_page() -> None:
    page = _page("v1", CURRENT)
    periods = document_periods(page)
    assert [(p.value, p.selected) for p in periods] == [("3316984", True), ("3270053", False)]
    assert periods[0].label == "2026-2027 - ESGI - BCH_SE3_000_ALT - Semestre 1"
    docs = school_documents(page)
    assert [d.title for d in docs] == [t for _, _, t, _ in CURRENT]  # pas la photo de profil
    assert docs[0].category == "CALENDRIERS"
    assert docs[0].updated == datetime(2026, 9, 4, 13, 34, tzinfo=PARIS)
    assert docs[0].doc_id == "tokCal"
    certs = school_certificates(page)
    assert [c.label for c in certs] == ["Télécharger mon certificat de scolarité 2024-2025"]
    assert certs[0].url == "https://myges.fr/documents/student/2024/school-certificate-view/pdf"


def test_documents_default_and_other_period(site: FakeDocsSite) -> None:
    with MyGESWeb("jdupont", "secret") as web:
        page = web.documents()
        assert page.period is not None
        assert page.period.value == "3316984"
        assert len(page.documents) == 3
        assert not site.ajax
        older = web.documents("3270053")
    assert older.period is not None
    assert older.period.value == "3270053"
    assert [d.title for d in older.documents] == ["Convention de stage"]
    assert site.ajax[0][f"{SELECT}_input"] == "3270053"
    assert site.ajax[0]["javax.faces.behavior.event"] == "valueChange"


def test_documents_unknown_period(site: FakeDocsSite) -> None:
    with MyGESWeb("jdupont", "secret") as web, pytest.raises(WebError, match="inconnue"):
        web.documents("42")


def test_download_cold_goes_through_cas(site: FakeDocsSite) -> None:
    """Sans session ouverte, ges-dl renvoie au CAS : connexion au passage, puis le fichier."""
    with MyGESWeb("jdupont", "secret") as web:
        name, content = web.download(f"{DL}tokAng")
    assert content == b"%PDF tokAng"
    assert name == "Dispatch examen anglais 11/12 (infra).pdf"
    assert site.logins == 1


def test_download_after_page_uses_sso(site: FakeDocsSite) -> None:
    with MyGESWeb("jdupont", "secret") as web:
        web.documents()
        _, content = web.download(f"{DL}tokCal")
    assert content == b"%PDF tokCal"
    assert site.logins == 1  # le CAS a délivré le ticket ges-dl sans redemander le mot de passe


def test_download_refuses_other_hosts() -> None:
    with MyGESWeb("jdupont", "secret") as web:
        for url in ("https://evilmyges.fr/x", "http://myges.fr/x", "https://example.com/x"):
            with pytest.raises(WebError, match="hors du site"):
                web.download(url)


# ---------------------------------------------------------------- CLI


@pytest.fixture
def account(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("MYGES_PASSWORD", "secret")
    return home


def test_cli_list_filter_and_periods(account: Path, site: FakeDocsSite) -> None:
    runner = CliRunner()
    listing = runner.invoke(app, ["documents"], env={"COLUMNS": "200"})
    assert listing.exit_code == 0, listing.output
    assert "Calendrier synoptique 2026-2027" in listing.output
    assert "Certificat de scolarité 2024-2025" in listing.output
    assert "Skolae" in listing.output

    partiels = runner.invoke(app, ["documents", "partiels"], env={"COLUMNS": "200"})
    assert "Dispatch examen anglais" in partiels.output
    assert "Calendrier" not in partiels.output

    periods = runner.invoke(app, ["documents", "--periods"], env={"COLUMNS": "200"})
    assert "1. 2026-2027" in periods.output
    assert "← affichée" in periods.output

    older = runner.invoke(app, ["documents", "-p", "2025-2026 semestre 3", "--json"])
    data = json.loads(older.output)
    assert data["period"].startswith("2025-2026")
    assert [d["title"] for d in data["documents"]] == ["Convention de stage"]

    unknown = runner.invoke(app, ["documents", "-p", "2019"])
    assert unknown.exit_code == 2
    assert "aucune période" in unknown.output


def test_cli_download_skips_present_and_takes_updates(
    account: Path, site: FakeDocsSite, tmp_path: Path
) -> None:
    runner = CliRunner()
    dest = tmp_path / "docs"
    first = runner.invoke(app, ["documents", "--download", str(dest)])
    assert first.exit_code == 0, first.output
    assert "4 téléchargé(s), 0 déjà présent(s)" in first.output.replace("\n", " ")
    cal = dest / "Calendriers" / "Calendrier synoptique 2026-2027.pdf"
    assert cal.read_bytes() == b"%PDF tokCal"
    assert cal.stat().st_mtime == datetime(2026, 9, 4, 13, 34, tzinfo=PARIS).timestamp()
    assert (dest / "Partiels" / "Dispatch examen anglais 11_12 (infra).pdf").exists()
    assert (dest / "Certificats" / "Certificat de scolarité 2024-2025.pdf").exists()

    again = runner.invoke(app, ["documents", "--download", str(dest)])
    assert "0 téléchargé(s), 4 déjà présent(s)" in again.output.replace("\n", " ")

    site.docs[0] = ("CALENDRIERS", "05/12/2026 09h00", "Calendrier synoptique 2026-2027", "tokNew")
    updated = runner.invoke(app, ["documents", "calendrier", "-d", str(dest)])
    assert "1 téléchargé(s), 0 déjà présent(s)" in updated.output.replace("\n", " ")
    assert cal.read_bytes() == b"%PDF tokNew"


def test_cli_wrong_password(
    home: Path, site: FakeDocsSite, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYGES_PASSWORD", "faux")
    result = CliRunner().invoke(app, ["documents"])
    assert result.exit_code == 1
    assert "mot de passe refusé" in result.output


# ---------------------------------------------------------------- Alertes


def _doc(cat: str, title: str, token: str, day: int = 1) -> SchoolDocument:
    return SchoolDocument(cat, title, datetime(2026, 12, day, 9, 0, tzinfo=PARIS), f"{DL}{token}")


def _snap(period: str, *docs: SchoolDocument) -> dict[str, Any]:
    return {"taken_at": 0, "documents": documents_section(period, docs)}


def _texts(changes: list[Change]) -> list[str]:
    assert {c.kind for c in changes} <= {"document"}
    return [c.text for c in changes]


def test_diff_documents() -> None:
    reg = _doc("INFORMATIONS GENERALES", "Règlement", "a")
    cal = _doc("CALENDRIERS", "Calendrier", "b")
    old = _snap("S1", reg, cal)
    assert diff({"taken_at": 0}, old) == []  # première lecture : rien de « nouveau »
    assert diff(old, old) == []

    new = _snap("S1", reg, cal, _doc("PARTIELS", "Tableau des épreuves", "c"))
    assert _texts(diff(old, new)) == ["Nouveau document (Partiels) : Tableau des épreuves"]

    redated = _snap("S1", reg, _doc("CALENDRIERS", "Calendrier", "b", day=5))
    assert _texts(diff(old, redated)) == ["Document mis à jour (Calendriers) : Calendrier"]

    replaced = _snap("S1", reg, _doc("CALENDRIERS", "Calendrier", "z"))
    assert _texts(diff(old, replaced)) == ["Document mis à jour (Calendriers) : Calendrier"]

    removed = _snap("S1", reg)
    assert diff(old, removed) == []

    semester = _snap("S2", _doc("STAGES", "Convention", "x"), _doc("PARTIELS", "Dates", "y"))
    assert _texts(diff(old, semester)) == [
        "Documents de l'école : nouvelle période « S2 » (2 documents)"
    ]


def test_stabilize_ignores_empty_documents_until_confirmed() -> None:
    old = _snap("S1", _doc("CALENDRIERS", "Calendrier", "b"))
    empty = _snap("S1")
    streaks: dict[str, int] = {}
    for _ in range(2):
        kept, streaks = stabilize(old, copy.deepcopy(empty), streaks)
        assert kept["documents"] == old["documents"]
    accepted, streaks = stabilize(old, copy.deepcopy(empty), streaks)
    assert accepted["documents"]["items"] == {}
    assert "documents" not in streaks


def test_watch_notifies_new_document(account: Path) -> None:
    runner = CliRunner()
    site = FakeDocsSite()
    with respx.mock(assert_all_called=False) as api:
        site.install(api)
        mock_api(api, fixture("getGrades"))
        ntfy = api.post("https://ntfy.sh/myges-t").mock(return_value=httpx.Response(200))
        first = runner.invoke(app, ["watch"], env={"COLUMNS": "200"})
        assert first.exit_code == 0, first.output
        assert "3 documents de l'école" in first.output
        assert not ntfy.called

        site.docs.append(("PARTIELS", "06/12/2026 10h00", "Planning des rattrapages", "tokRat"))
        second = runner.invoke(app, ["watch"])
    assert second.exit_code == 0, second.output
    assert "Nouveau document (Partiels) : Planning des rattrapages" in second.output
    assert ntfy.call_count == 1
    sent = ntfy.calls.last.request
    assert "Planning des rattrapages" in sent.content.decode()
    assert "student-documents" in sent.headers["Actions"]


def test_watch_survives_site_failure(account: Path) -> None:
    """Site myges.fr en panne : les alertes de l'API passent, les documents sont gardés."""
    runner = CliRunner()
    with respx.mock(assert_all_called=False) as api:
        FakeDocsSite().install(api)
        mock_api(api, fixture("getGrades"))
        api.post("https://ntfy.sh/myges-t").mock(return_value=httpx.Response(200))
        assert runner.invoke(app, ["watch"]).exit_code == 0
    state_file = next((account / "xdg_state_home" / "myges").glob("watch-*.json"))
    before = json.loads(state_file.read_text())["snapshot"]["documents"]
    with respx.mock(assert_all_called=False) as api:
        api.route(host="myges.fr").mock(return_value=httpx.Response(503))
        api.route(host="ges-cas.kordis.fr").mock(return_value=httpx.Response(503))
        updated = fixture("getGrades")
        updated["result"][1]["grades"] = [11.0]
        mock_api(api, updated)
        api.post("https://ntfy.sh/myges-t").mock(return_value=httpx.Response(200))
        result = runner.invoke(app, ["watch"])
    assert result.exit_code == 0, result.output
    assert "Nouvelle note" in result.output
    assert "Documents de l'école non relus" in result.output
    assert json.loads(state_file.read_text())["snapshot"]["documents"] == before


def test_watch_without_password_skips_documents(home: Path) -> None:
    with respx.mock(assert_all_called=False) as api:
        mock_api(api, fixture("getGrades"))
        result = CliRunner().invoke(app, ["watch"])
        assert not any(c.request.url.host == "myges.fr" for c in api.calls)
    assert result.exit_code == 0, result.output
    assert "documents de l'école" not in result.output
    assert os.environ.get("MYGES_PASSWORD") is None


# ---------------------------------------------------------------- MCP


@pytest.mark.anyio
async def test_mcp_tools(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("mcp")
    from test_mcp import call, call_error

    site = FakeDocsSite()
    with respx.mock(assert_all_called=False) as router:
        site.install(router)
        no_password = await call_error("school_documents")
        monkeypatch.setenv("MYGES_PASSWORD", "secret")
        listing = await call("school_documents", query="règlement")
        older = await call("school_documents", period="2")
        bad = await call_error("school_documents", period="1999")
        saved = await call("download_school_documents", query="partiels", directory=str(tmp_path))
    assert "--save-password" in no_password
    assert [d["title"] for d in listing["documents"]] == ["Règlement intérieur 26-27"]
    assert listing["documents"][0]["category"] == "INFORMATIONS GENERALES"
    assert listing["certificates"] == []  # filtrés par la recherche
    assert older["period"].startswith("2025-2026")
    assert "aucune période" in bad
    assert saved["downloaded"] == [
        str(tmp_path / "Partiels" / "Dispatch examen anglais 11_12 (infra).pdf")
    ]
