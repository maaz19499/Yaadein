from dataclasses import dataclass

# Digital invitations are a flat-price product (paise). The server owns this value;
# the client never sends an amount.
INVITATION_PRICE_PAISE = 149900


@dataclass(frozen=True)
class Plan:
    code: str
    storage_days: int
    upload_days: int
    # Price in paise. 0 = free, None = not purchasable online.
    price_paise: int | None

    @property
    def is_free(self) -> bool:
        return self.price_paise == 0


PLANS: dict[str, Plan] = {
    "starter": Plan("starter", storage_days=7, upload_days=3, price_paise=0),
    "free": Plan("free", storage_days=7, upload_days=3, price_paise=0),
    "basic": Plan("basic", storage_days=30, upload_days=7, price_paise=59900),
    "premium": Plan("premium", storage_days=90, upload_days=14, price_paise=99900),
    "elite": Plan("elite", storage_days=365, upload_days=30, price_paise=None),
    "professional": Plan(
        "professional", storage_days=365, upload_days=30, price_paise=None
    ),
}

# The frontend's "Pro" host plan is stored as "premium".
PLAN_ALIASES: dict[str, str] = {"pro": "premium"}


@dataclass(frozen=True)
class AddOn:
    code: str
    price_paise: int
    extra_upload_days: int


ADDONS: dict[str, AddOn] = {
    "qr_2_days": AddOn("qr_2_days", price_paise=5000, extra_upload_days=2),
    "qr_5_days": AddOn("qr_5_days", price_paise=10000, extra_upload_days=5),
}


def get_addons(codes: list[str]) -> list[AddOn]:
    unique = list(dict.fromkeys(codes))
    unknown = [c for c in unique if c not in ADDONS]
    if unknown:
        raise ValueError(f"Unknown add-ons: {unknown}")
    return [ADDONS[c] for c in unique]


def get_plan(code: str | None) -> Plan:
    key = (code or "").strip().lower()
    key = PLAN_ALIASES.get(key, key)
    plan = PLANS.get(key)
    if plan is None:
        raise ValueError(f"Unknown plan: {code!r}")
    return plan
