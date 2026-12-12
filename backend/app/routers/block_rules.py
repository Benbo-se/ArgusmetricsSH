"""A website's blocking rules (#221).

- GET    /block-rules             the rules, any role
- POST   /block-rules             add one, owner or admin
- DELETE /block-rules/{rule_id}   remove one, owner or admin

There is no changing a rule: it is one short value, and a changed rule would
keep a count of what the old one turned away. Delete it and add another.

The roles and the row-level security policies say the same thing, as they do
for annotations. Session only.
"""
import logging
from typing import List

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.database import get_db, set_rls_context
from app.models.block_rule import BlockRule
from app.models.user import User
from app.models.website_member import MemberRole
from app.routers.auth import get_current_user
from app.schemas.block_rule import BlockRuleCreate, BlockRuleResponse
from app.services import block_rules
from app.services.team_service import require_website_role_or_404

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/block-rules", tags=["block-rules"])


@router.get("", response_model=List[BlockRuleResponse])
def list_block_rules(
    website_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """The website's rules, oldest first, each with what it has turned away."""
    require_website_role_or_404(db, current_user.email, website_id, MemberRole.VIEWER)
    return block_rules.list_rules(db, website_id)


@router.post("", response_model=BlockRuleResponse, status_code=status.HTTP_201_CREATED)
def create_block_rule(
    body: BlockRuleCreate,
    website_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Add a rule. It acts on what arrives from now on."""
    require_website_role_or_404(db, current_user.email, website_id, MemberRole.ADMIN)

    if body.apply_to_history and body.kind not in block_rules.HISTORY_KINDS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="An address is never stored, so there is nothing earlier to leave out",
        )
    if block_rules.find(db, website_id, body.kind, body.value):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="That rule is already on the list",
        )
    if not block_rules.has_room(db, website_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"A website can hold {block_rules.MAX_PER_WEBSITE} rules. "
                "Delete one to add another."
            ),
        )

    rule = BlockRule(website_id=website_id, kind=body.kind, value=body.value)
    db.add(rule)
    db.commit()
    db.refresh(rule)

    # The rows already stored (#221), labelled and not deleted. The caller's
    # role on this website is checked above; changing pageviews takes the job
    # context, which also gives the statement the job's longer ceiling.
    if body.apply_to_history:
        set_rls_context(db, context="job")
        rule.history_labelled = block_rules.label_history(db, rule)
        db.commit()
        db.refresh(rule)
    logger.info(f"Block rule created: id={rule.id}, website_id={website_id}, kind={rule.kind}")
    return block_rules.as_dict(rule)


@router.delete("/{rule_id}")
def delete_block_rule(
    rule_id: int,
    website_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Remove a rule. What it turned away while it stood is not brought back:
    it was never stored. What it labelled of the earlier rows counts again."""
    require_website_role_or_404(db, current_user.email, website_id, MemberRole.ADMIN)
    # Filtered on the website the caller was just checked against, so the id
    # of somebody else's rule finds nothing whatever the policies say.
    rule = db.query(BlockRule).filter(
        BlockRule.id == rule_id, BlockRule.website_id == website_id
    ).first()
    if not rule:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rule not found")
    # What the rule labelled counts again: the label comes off before the
    # rule goes, in the same transaction.
    if rule.history_labelled:
        set_rls_context(db, context="job")
        block_rules.unlabel_history(db, rule)
    db.delete(rule)
    db.commit()
    logger.info(f"Block rule deleted: id={rule_id}, website_id={website_id}")
    return {"success": True, "message": "Rule deleted"}
