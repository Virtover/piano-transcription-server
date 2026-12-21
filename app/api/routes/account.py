import logging

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel

from app.auth import AuthenticatedUser, current_user, signed_in_user
from app.worker.tasks import delete_account as delete_user_account


router = APIRouter(prefix="/account", tags=["account"])
logger = logging.getLogger(__name__)


@router.delete("", status_code=204)
def delete_account(user: AuthenticatedUser | None = Depends(current_user)) -> Response:
    if user is None:
        raise HTTPException(status_code=409, detail="Accounts are disabled when billing is disabled")
    delete_user_account(user.user_id)
    return Response(status_code=204)


class TitleResponse(BaseModel):
    # What an administrator gave the signed-in account: a title apps show on
    # its balance, the reason shown with it, and unlimited transcriptions.
    # All empty for none, or without sign-in.
    title: str | None = None
    title_reason: str | None = None
    granted_unlimited: bool = False


@router.get("/title", response_model=TitleResponse)
def title(user: AuthenticatedUser | None = Depends(signed_in_user)) -> TitleResponse:
    """The account's title, on any server: with billing, /api/billing/balance
    has it too."""
    from app.api.routes.billing import account_title
    try:
        return TitleResponse(**account_title(user.email if user else None))
    except Exception as error:
        # Unknown, not "none": apps keep the title they have.
        logger.warning("Account title unavailable: %s", type(error).__name__)
        raise HTTPException(status_code=503, detail="The account's title is unavailable now") from error
