"""`ads`: the made-up full-screen ads developers' apps show when idle; see
app.developer_ads. Adding or replacing one asks first. Ending one keeps it,
ended, so its ID can be used again with --replace; its images stay stored.
Images are uploaded only from the admin web page: this command runs in the
API's container, which sees no files of the host."""

from app import developer_ads
from app.admin.common import AdminError, check_reason, finish, print_json, proceed, say
from app.worker import tasks


# --- Data ---------------------------------------------------------------------

def listing(ended: bool = False) -> list[dict]:
    """The ads, newest first, each with its state: shown or ended."""
    found = []
    for row in tasks.billing.developer_ads(ended=ended):
        item = developer_ads.from_row(row)
        if item is None:
            found.append({"id": row["id"], "state": "invalid", "ended_at": row["ended_at"]})
        else:
            found.append({**item, "state": "ended" if item["ended_at"] else "shown"})
    return found


def find(ad_id: str) -> dict | None:
    rows = tasks.billing.read("SELECT * FROM developer_ads WHERE id = ?", (ad_id,))
    return developer_ads.from_row(dict(rows[0])) if rows else None


def free_id(base: str) -> str:
    """base, or base-2, base-3, ..., whichever no ad has, ended ones included."""
    taken = {row["id"] for row in tasks.billing.read(
        "SELECT id FROM developer_ads WHERE id = ? OR id LIKE ?", (base, base + "-%")
    )}
    number = 1
    candidate = base
    while candidate in taken:
        number += 1
        candidate = f"{base}-{number}"
    return candidate


def build(fields: dict, uploads: list[bytes], keep_images: list[str] | None = None) -> tuple[dict, list[tuple[str, str, bytes]]]:
    """A checked ad and its new images (ID, media type, bytes), or AdminError.
    keep_images are IDs of images already stored, kept in front of the new
    ones, in their order, as when an ad is replaced."""
    images = []
    for data in uploads:
        try:
            image_id, media_type = developer_ads.check_image(data)
        except developer_ads.InvalidAd as error:
            raise AdminError(str(error)) from None
        images.append((image_id, media_type, data))
    keep = list(keep_images or [])
    missing = set(keep) - tasks.billing.developer_ad_image_ids(keep) if keep else set()
    if missing:
        raise AdminError(f"No stored image {sorted(missing)[0]}")
    ids = keep + [image_id for image_id, _, _ in images if image_id not in keep]
    try:
        item = developer_ads.check({**fields, "images": list(dict.fromkeys(ids))})
    except developer_ads.InvalidAd as error:
        raise AdminError(str(error)) from None
    return item, images


def describe_item(item: dict) -> str:
    art = f"{len(item['images'])} image(s)" if item["images"] else f"drawing: {item['art']}"
    colors = " to ".join(item["colors"]) if item["colors"] else "random colours"
    return f"{item['product']}: {item['headline']} ({art}, font {item['font']}, {colors})"


def add_plan(item: dict, images: list[tuple[str, str, bytes]], replace: bool) -> dict:
    existing = find(item["id"])
    if existing is not None and not replace:
        raise AdminError(f"An ad {item['id']} exists; replace it, or choose another ID")
    stored = tasks.billing.developer_ad_image_ids([image_id for image_id, _, _ in images])
    return {
        "id": item["id"],
        "replaces": existing is not None,
        # So a change meanwhile needs a new review on the page.
        "replaced": existing,
        **{name: item[name] for name in developer_ads.CONTENT_FIELDS},
        "new_images": [
            {"id": image_id, "media_type": media_type, "bytes": len(data)}
            for image_id, media_type, data in images if image_id not in stored
        ],
    }


def add(item: dict, images: list[tuple[str, str, bytes]], replace: bool, actor: str, reason: str | None = None) -> dict:
    """Store the ad and its new images, or replace the ad with its ID when
    replace is given. The audit entry is written in the same transaction."""
    reason = check_reason(reason)
    try:
        item = developer_ads.check(item)
        for image_id, _, data in images:
            if developer_ads.check_image(data)[0] != image_id:
                raise developer_ads.InvalidAd("An image changed after it was checked")
    except developer_ads.InvalidAd as error:
        raise AdminError(str(error)) from None
    known = {image_id for image_id, _, _ in images} | tasks.billing.developer_ad_image_ids(item["images"])
    if set(item["images"]) - known:
        raise AdminError("An image of the ad is not stored; upload it again")
    try:
        replaced = tasks.billing.save_developer_ad(
            developer_ads.to_row(item), images, actor, describe_item(item)[:200], reason, replace,
            developer_ads.MAX_STORED, developer_ads.MAX_ACTIVE, developer_ads.MAX_IMAGES_STORED,
        )
    except ValueError as error:
        raise AdminError(str(error)) from None
    return {"id": item["id"], "replaced": replaced, "images": len(item["images"])}


def end_plan(ad_id: str) -> dict:
    item = find(ad_id) if developer_ads.ID_PATTERN.fullmatch(ad_id or "") else None
    if item is None:
        raise AdminError(f"No ad {ad_id}")
    return {"id": item["id"], "state": "ended" if item["ended_at"] else "shown", "product": item["product"]}


def end(ad_id: str, actor: str, reason: str | None = None) -> dict:
    reason = check_reason(reason)
    end_plan(ad_id)
    return {"id": ad_id, "changed": tasks.billing.end_developer_ad(ad_id, actor, reason)}


# --- Command line -------------------------------------------------------------

def run_list(args) -> None:
    found = listing(ended=args.all)
    if args.json:
        print_json(found)
        return
    if not found:
        print("No developer ads" + ("" if args.all else "; --all also lists ended ones"))
        return
    for item in found:
        if item["state"] == "invalid":
            print(f"{item['id']} [invalid: not shown; replace or end it]")
            continue
        print(f"{item['id']} [{item['state']}]\n  {describe_item(item)}\n  {item['body']}\n  Button: {item['cta']}\n")


def run_add(args) -> None:
    if args.id is None:
        if args.replace:
            raise AdminError("--replace needs the ID of the ad to replace")
        args.id = free_id(developer_ads.id_from_product(args.product))
    item, images = build({
        "id": args.id, "product": args.product, "headline": args.headline,
        "body": args.body.replace("\\n", "\n"), "cta": args.cta, "font": args.font, "art": args.art,
        "colors": args.colors,
    }, [])
    plan = add_plan(item, images, args.replace)
    say(args, ("Replaces the ad with this ID. " if plan["replaces"] else "") + "Developers' apps will show: " + describe_item(item))
    if not proceed(args, plan, question="Store it?", would="It will be stored"):
        return
    result = add(item, images, args.replace, args.by, args.reason)
    finish(args, result, f"Stored {item['id']}; developers' apps show it after their next refresh", ["ads", "end", item["id"]])


def run_end(args) -> None:
    plan = end_plan(args.id)
    if plan["state"] == "ended":
        say(args, f"{plan['id']} has already ended")
        if args.json:
            print_json({"dry_run": args.dry_run, "result": {"id": plan["id"], "changed": False}})
        return
    say(args, f"{plan['id']}: {plan['product']}")
    if not proceed(args, plan, question="End it now?", would="It will no longer be shown"):
        return
    result = end(args.id, args.by, args.reason)
    finish(args, result, f"{args.id} has ended")
