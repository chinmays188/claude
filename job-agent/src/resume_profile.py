import json

from state import ROOT

# Split out of tailoring.py so outreach.py/company_outreach.py/linkedin_messages.py
# can read the candidate's real profile without importing tailoring.py itself —
# that import would be circular once tailoring.py needs to call outreach.py
# directly (to draft outreach immediately after a resume is approved, instead
# of waiting for the next full orchestrator run).
MASTER_RESUME_PATH = ROOT / "resume" / "master_resume.json"


def load_master_resume():
    with open(MASTER_RESUME_PATH) as f:
        return json.load(f)


def flat_role_bullets(role):
    """Flattens a role's intro lines + grouped bullets into one plain list
    of strings — used wherever a prompt just needs the candidate's real
    accomplishments as context (outreach drafting, LinkedIn replies), not
    the PDF's groups/sub-headings structure itself."""
    texts = [line["text"] for line in role.get("intro_lines", [])]
    for group in role.get("groups", []):
        texts.extend(b["text"] for b in group["bullets"])
    return texts
