from pathlib import Path

from fastapi import APIRouter

from gridwise_engine.config.house_profile import HouseProfile

router = APIRouter()

_DEFAULT_PROFILE_PATH = Path(__file__).parent.parent.parent.parent / "config" / "houses" / "house_default.yaml"


@router.get("/")
async def get_house_profile(house_id: str = "house_default") -> dict:
    if house_id != "house_default":
        alt = _DEFAULT_PROFILE_PATH.parent / f"{house_id}.yaml"
        path = alt if alt.exists() else _DEFAULT_PROFILE_PATH
    else:
        path = _DEFAULT_PROFILE_PATH
    profile = HouseProfile.from_yaml(path)
    return profile.model_dump()
