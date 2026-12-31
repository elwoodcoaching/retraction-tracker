import os
"""The master list: one entry per paper, honest dates, and nobody called retracted by mistake."""
import datetime as dt, os, sys, tempfile
os.environ["TRACKER_STATE"] = tempfile.mkdtemp(); os.environ["TRACKER_SITE_DATA"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import common, notices, master, quiet
master.EXTRA = ""       # the real additions would swamp a seven-paper test
k = notices.true_kind
T = "Sleep and memory in older adults: a trial"
# what a notice really is
assert k("Correction", ["Retraction notice to \u201c" + T + "\u201d"], "10.1016/x") == "Retraction"
assert k("Correction", ["Erratum to " + T], "10.1016/x") == "Correction"
assert k("Retraction", ["Correction to \u2018" + T + "\u2019"], "10.1002/x") == "Correction"
assert k("Retraction", ["Expression of Concern: " + T], "10.1042/x") == "Concern"
assert k("Retraction", [T], "10.4103/x") is None                                   # the paper pointing at its own notice
assert k("Retraction", ["RETRACTED: Addressing hearing loss at all ages"], "10.1016/s2468-2667(23)00083-x") is None   # a commentary, not its subject
assert k("Retraction", ["WITHDRAWN: Editorial"], "10.1016/x") is None
assert k("Withdrawal", ["WITHDRAWN: Data on " + T], "10.1016/x") is None
assert k("Retraction", ["RETRACTED: Lee et al. " + T], "10.3390/x") == "Retraction"
assert k("Retraction", ["Retraction"], "10.1111/x") == "Retraction" and k("Retraction", [], "10.1111/x") == "Retraction"
assert k("Retraction", ["Statement of Retraction"], "10.1080/x") == "Retraction" and k("Retraction", ["Publisher's Notice"], "10.1177/x") == "Retraction"
# dates: the print issue's date never wins, nor a notice "dated" to the paper it retracts
it = lambda created, upd: ({"created": {"date-time": created + "T00:00:00Z", "date-parts": [[int(x) for x in created.split("-")]]}}, {"updated": {"date-parts": [[int(x) for x in upd.split("-")]]}})
assert notices.notice_date(*it("2026-12-10", "2027-03-01")) == "2026-12-10"
assert notices.notice_date(*it("2026-12-10", "2026-12-05")) == "2026-12-05"
assert notices.notice_date(*it("2026-12-10", "2020-01-01")) == "2026-12-10"

# does the notice name the paper it is linked to?
P = "Human DNA polymerase theta harbors DNA end-trimming activity critical for DNA repair"
assert master.agrees("Retraction Notice to: " + P, P) and master.agrees("Retraction", P) and master.agrees("Retraction Note to: Proceedings of Data Analytics and Management", "RETRACTED CHAPTER: " + T)
assert not master.agrees("Retraction Notice to: " + P, "Sequential requirements for distinct domains during theta-mediated end joining")
assert not master.agrees("Retraction Notice to: " + P, "Comment on: " + P)
assert master.not_a_paper("Retraction Note to: " + T) == master.not_a_paper("WITHDRAWN: Corrigendum to " + T) == 1 and master.not_a_paper("RETRACTED: " + T) == 0
assert master.not_a_paper(T, "retraction notice; journal article") == 2 and master.not_a_paper("Removal of lead ions from wastewater") == 0
c = common.db(); c.executescript(quiet.SCHEMA)
for col in ("publisher", "notice_doi", "orig_date", "country", "authors", "title", "pmid"): c.execute(f"ALTER TABLE rw ADD COLUMN {col} TEXT")
rw = lambda d, day, nature="Retraction", reasons="", pmid="": c.execute("INSERT INTO rw(target_doi,nature,date,reasons,title,pmid) VALUES(?,?,?,?,?,?)", (d, nature, day, reasons, T, pmid))
cr = lambda n, t, day, kind="Retraction": c.execute("INSERT INTO notices VALUES(?,?,?,?,?)", (n, t, kind, day, "J"))
pm = lambda p, d, day: c.execute("INSERT INTO pmr(pmid,doi,since) VALUES(?,?,?)", (p, d, day))
cr("10.1/n1", "10.1/a", "2026-01-05"); rw("10.1/a", "2021-03-01", pmid="11"); pm("11", "10.1/a", "2021-04-01")      # in all three: counted once, by the hand-checked date
cr("10.1/n2", "10.1/b", "2026-01-05"); pm("12", "10.1/b", "2025-12-20")                                               # no Retraction Watch: the earlier date
rw("10.1/c", "2020-01-01", pmid="13"); pm("13", "10.1/wrong-doi", "2020-01-01")                                       # same paper by PubMed number
pm("14", None, "2024-01-01"); pm("15", "10.1/d", None)
cr("10.1/n3", "10.1/e", "2025-05-05"); c.execute("INSERT INTO rwx VALUES('9','','10.1/n3','2025-05-01','t','j','p','')")   # no DOI on file: matched through its notice
c.execute("INSERT INTO rwx VALUES('10','14','','2024-01-02','t','j','p','')")                                          # and through its PubMed number
rw("10.1/f", "2019-01-01"); rw("10.1/f", "2019-06-01", "Reinstatement"); cr("10.1/n4", "10.1/g", "2099-01-01")
cr("10.1/n5", "10.1/h", "2025-01-01", "Correction"); c.commit()
assert master.build(c) == 7, master.build(c)
g = {r[0]: r[1:] for r in c.execute("SELECT key, date, sources FROM retracted")}
assert g == {"10.1/a": ("2021-03-01", "CR+RW+PM"), "10.1/b": ("2025-12-20", "CR+PM"), "10.1/c": ("2020-01-01", "RW+PM"), "rw:10": ("2024-01-02", "RW+PM"),
             "10.1/d": (None, "PM"), "10.1/e": ("2025-05-01", "CR+RW"), "10.1/g": (None, "CR")}, g
# a new link waits for its title check, and a wrong one stays out unless another source agrees
new = lambda n, t, title: {"DOI": n, "title": [title], "created": {"date-time": "2026-12-01T00:00:00Z", "date-parts": [[2026, 12, 1]]}, "container-title": ["J"],
                           "update-to": [{"DOI": t, "type": "retraction", "source": "publisher", "updated": {"date-parts": [[2026, 12, 1]]}}]}
notices._store(c, [new("10.1001/n8", "10.1001/right", "Retraction notice to: " + P), new("10.1001/n9", "10.1001/wrong", "Retraction notice to: " + P)])
assert not {"10.1001/right", "10.1001/wrong"} & set(master.gather(c))
master.vet(c, common.Budget(1), lambda *a, **k: None); assert not {"10.1001/right", "10.1001/wrong"} & set(master.gather(c))       # Crossref down: still waiting
master.vet(c, common.Budget(1), lambda *a, **k: {"message": {"items": [{"DOI": "10.1001/right", "title": [P]}, {"DOI": "10.1001/wrong", "title": ["Something else entirely about wheat rust"]}]}})
assert "10.1001/right" in master.gather(c) and "10.1001/wrong" not in master.gather(c)
rw("10.1001/wrong", "2026-12-02"); assert "10.1001/wrong" in master.gather(c)
c.execute("DELETE FROM notices WHERE notice_doi IN ('10.1001/n8','10.1001/n9')"); c.execute("DELETE FROM rw WHERE target_doi='10.1001/wrong'")
assert master.problems(c)                                                                 # seven papers would never pass the gate
# Retraction Watch's date is a placeholder when it is the paper's own, or the day IEEE posted an old conference paper
P = master.placeholder
assert P("10.1/x", "2015-03-01", "2015-03-01") and not P("10.1/x", "2015-03-02", "2015-03-01") and not P("10.1/x", "2015-03-01", None)
assert P("10.1109/x.2011.1", "2011-06-16", "2011-05-06") and not P("10.1109/x.2011.1", "2012-06-16", "2011-05-06")
assert not P("10.1109/x.2021.1", "2021-06-16", "2021-05-06") and not P("10.1016/x", "2011-06-16", "2011-05-06")
rw("10.1/samed", "2015-01-01"); c.execute("UPDATE rw SET orig_date='2015-01-01' WHERE target_doi='10.1/samed'")
assert master.when(master.gather(c)["10.1/samed"]["dates"]) is None
cr("10.1/n8", "10.1/samed", "2016-02-02"); assert master.when(master.gather(c)["10.1/samed"]["dates"]) == "2016-02-02"
c.execute("DELETE FROM rw WHERE target_doi='10.1/samed'"); c.execute("DELETE FROM notices WHERE notice_doi='10.1/n8'")
assert master.not_a_paper("SOGC Guideline Retirement Notice No. 1") == 1
# a duplicate folds into its paper; an entry with no partner in same.csv is not a paper
cr("10.1016/j.ejmg.2015.10.013", "10.1016/j.ejmg.2015.10.013", "2016-01-01"); rw("10.3109/19401736.2015.1033712", "2016-01-01"); rw("10.1136/gut.2007.128405", "2016-01-01")
g = master.gather(c); assert "10.3109/19401736.2015.1033712" in g and "10.1016/j.ejmg.2015.10.013" not in g and "10.1136/gut.2007.128405" not in g
c.execute("DELETE FROM rw WHERE target_doi IN ('10.3109/19401736.2015.1033712','10.1136/gut.2007.128405')"); c.execute("DELETE FROM notices WHERE notice_doi LIKE '10.1016/j.ejmg%'")
# Retraction Watch has 2,200 IEEE papers with no DOI: same.csv supplies it, once, and the date it gives them isn't a retraction date
if "10.1109/esiat.2010.5568976" in open(os.path.join(os.path.dirname(master.__file__), "seed", "same.csv")).read():
    c.execute("INSERT INTO rwx(rid,date,title,publisher,reasons) VALUES('13473','2010-09-07','Discussion on teaching','IEEE: Institute','')")
    old, master.EXTRA = master.EXTRA, os.path.join(os.path.dirname(master.__file__), "seed", "extra.csv")
    g = master.gather(c); master.EXTRA = old; e = g["10.1109/esiat.2010.5568976"]
    assert e["doi"] == "10.1109/esiat.2010.5568976" and "rw:13473" not in g and e["dates"] == {"RW": None}, e
    c.execute("DELETE FROM rwx WHERE rid='13473'")
    assert "10.12694/scpe.v26i3.4323" in g and g["10.12694/scpe.v26i3.4323"]["dates"]["CR"] == "2026-11-19"
# withdrawn because it was out of date is not a retraction; withdrawn as out of date AND unreliable is
rw("10.1/old", "2015-01-01", reasons="Withdrawn as Out of Date;"); cr("10.1/n7", "10.1/old", "2015-01-01"); rw("10.1/oldbad", "2015-01-01", reasons="Withdrawn as Out of Date;Unreliable Data;")
g = master.gather(c); assert "10.1/old" not in g and "10.1/oldbad" in g
c.execute("DELETE FROM rw WHERE target_doi LIKE '10.1/old%'"); c.execute("DELETE FROM notices WHERE notice_doi='10.1/n7'")
# a notice titled "[Retracted] ..." is not a second paper, and versions of one paper count once
c.execute("INSERT INTO nfield(doi,title) VALUES('10.3892/x.2019.1',?),('10.3892/x.2026.9',?),('10.1109/a.1',?),('10.1109/b.2',?)", (T, "[Retracted] " + T, "Retracted: " + T, "Retracted: " + T))
pm("91", "10.3892/x.2019.1", "2026-09-01"); cr("10.3892/x.2026.9", "10.3892/x.2026.9", None)
for d in ("10.1109/a.1", "10.1109/b.2"): cr(d, d, None)                                      # one paper sold to two conferences: both were retracted
rw("10.1002/14651858.cd000001", "2015-05-05"); rw("10.1002/14651858.cd000001.pub2", "2014-04-04"); rw("10.12688/f1000research.77.1", "2020-01-01"); rw("10.12688/f1000research.77.2", "2020-02-01")
g = master.gather(c)
assert "10.3892/x.2019.1" in g and "10.3892/x.2026.9" not in g and {"10.1109/a.1", "10.1109/b.2"} <= set(g)
assert "10.1002/14651858.cd000001.pub2" not in g and master.when(g["10.1002/14651858.cd000001"]["dates"]) == "2014-04-04" and "10.12688/f1000research.77.2" not in g
c.execute("DELETE FROM nfield"); c.execute("DELETE FROM pmr WHERE pmid='91'"); c.execute("DELETE FROM notices WHERE notice_doi=target_doi"); c.execute("DELETE FROM rw WHERE target_doi LIKE '10.1%2%/%0%' AND target_doi NOT LIKE '10.1/%'")
c.execute("DELETE FROM rw"); c.execute("DELETE FROM notices"); assert master.build(c) == 7                             # a lost source never shrinks the list
print("master list: all cases passed")
