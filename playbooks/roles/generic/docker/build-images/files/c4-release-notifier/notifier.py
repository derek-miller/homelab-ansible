"""Post new Control4 Composer and Control4.Jailbreak releases to Discord.

Two sources, each with its own webhook:
  composer   two feeds, one card per full version:
             installer      Control4's Updates SOAP service; a release is a
                            GetVersions entry ending in "+Composer", with its
                            installers listed by GetPackagesByVersion
             in-app update  Snap One's public resource catalog, which Composer's
                            own updater reads; it holds only the current build
                            per product, and betas are never announced
  jailbreak  GitHub releases of black-ops-drivers/Control4.Jailbreak, keyed on tag

Products named in COMPOSER_EXCLUDE_PRODUCTS, comma-separated and spelt as the
installer file names spell them (e.g. ComposerNext), are dropped from both
feeds as they are read, so none of their installers is posted or recorded.
Taking one off the list announces the catalog's current build of it and its
installers in the newest RESCAN_NEWEST_VERSIONS installer-feed versions;
older installer-feed versions scanned while it was excluded are not read
again.

A release is announced the first time it is seen, not when it compares
greater than the last one: Composer moved from 4.x to 2026.M.D.build
numbering, so "newest" is not a stable ordering across the change.

The catalog's download links are signed and expire 6 hours after they are
issued, so a card with in-app update links is edited every poll with fresh
ones while the catalog serves its build, and once more to withdraw them when
it stops. One whose in-app links are all for excluded products is left as it
is while the catalog serves its build. Items found later for a build whose card
has in-app update links go onto that card with the poll's edit, or onto a card
of their own if it was deleted or is not edited that poll. Installer and
jailbreak cards are never edited.

To post a release again, e.g. to test the webhooks, drop it from state and
wait for the next poll or restart the service:
  python notifier.py forget composer 2026.9.16.642
  python notifier.py forget composer 2026.9.16.717
  python notifier.py forget jailbreak v9
"""

import contextlib
import fcntl
import json
import os
import random
import re
import sys
import time
import uuid
import xml.etree.ElementTree as ET
from typing import Callable, NamedTuple, Optional

import requests

# Values are stripped because ansible-vault encrypt_string keeps the trailing
# newline of whatever was typed.
COMPOSER_WEBHOOK_URL = os.environ.get("COMPOSER_WEBHOOK_URL", "").strip()
JAILBREAK_WEBHOOK_URL = os.environ.get("JAILBREAK_WEBHOOK_URL", "").strip()

STATE_FILE = os.environ.get("STATE_FILE", "/data/state.json")
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "1800"))
ONCE = os.environ.get("ONCE", "false").strip().lower() == "true"
COMPOSER_EXCLUDE_PRODUCTS = {
    p.strip().lower()
    for p in os.environ.get("COMPOSER_EXCLUDE_PRODUCTS", "").split(",")
    if p.strip()
}

UPDATES_NS = "http://services.control4.com/updates/v2_0/"
UPDATES_URL = "https://services.control4.com/Updates2x/v2_0/Updates.asmx"
# Composer's updater adds an X-Context header naming the dealer account, which
# makes the catalog serve that account's targeted betas. Responses are cached
# for 4 hours unless the query carries an unseen downloadNonce, so a plain
# request can return download links that have already expired.
CATALOG_URL = "https://resources.snapone.com/api/v1/public/resources/application"
JAILBREAK_REPO = os.environ.get("JAILBREAK_REPO", "black-ops-drivers/Control4.Jailbreak").strip()
RESCAN_NEWEST_VERSIONS = 3

COMPOSER_COLOR = 0xE6332A
JAILBREAK_COLOR = 0x24292F

# Discord's limits on one message: each embed's description, the embeds, and
# their author names, titles, descriptions and footers counted together.
EMBED_DESCRIPTION_MAX = 4096
MESSAGE_EMBEDS_MAX = 10
MESSAGE_TEXT_MAX = 6000

OS_NAMES = {"windows": "Windows", "macos": "macOS", "linux": "Linux"}

session = requests.Session()
jailbreak_cache = {"etag": None, "releases": []}
# Full versions of the general Composer builds the catalog served this poll,
# or None if it could not be read, and those of excluded products apart.
catalog_served = {"versions": None, "excluded": set()}


def log(message):
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {message}", flush=True)


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_state(state):
    tmp = f"{STATE_FILE}.tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)
    os.replace(tmp, STATE_FILE)


@contextlib.contextmanager
def locked_state():
    """Read, modify and write state under a lock shared with `forget`.

    Every write goes through here and starts from the file rather than a copy
    held across a poll, so a `forget` that lands mid-poll is not overwritten.
    """
    with open(f"{STATE_FILE}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = load_state()
        yield state
        save_state(state)


def soap(action, inner):
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/" '
        f'xmlns:upd="{UPDATES_NS}"><soap:Body>{inner}</soap:Body></soap:Envelope>'
    )
    r = session.post(
        UPDATES_URL,
        data=body.encode(),
        headers={
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": f'"{UPDATES_NS}{action}"',
        },
        timeout=30,
    )
    r.raise_for_status()
    return ET.fromstring(r.content)


def version_key(version):
    return tuple(int(p) for p in re.findall(r"\d+", version.split("-")[0]))


def composer_versions():
    root = soap(
        "GetVersions",
        "<upd:GetVersions><upd:currentVersion>3.0.0</upd:currentVersion></upd:GetVersions>",
    )
    found = [e.text for e in root.iter(f"{{{UPDATES_NS}}}string") if e.text]
    return sorted((v for v in found if v.endswith("+Composer")), key=version_key)


def composer_packages(version):
    root = soap(
        "GetPackagesByVersion",
        "<upd:GetPackagesByVersion><upd:version>"
        f"{version}"
        "</upd:version></upd:GetPackagesByVersion>",
    )
    packages = []
    for pkg in root.iter(f"{{{UPDATES_NS}}}Package"):
        name = pkg.findtext(f"{{{UPDATES_NS}}}Name", "")
        if not name.lower().startswith("composer") or excluded(name):
            continue
        packages.append(
            {
                "name": name,
                "url": pkg.findtext(f"{{{UPDATES_NS}}}Url", "").replace("http://", "https://", 1),
                "size": int(pkg.findtext(f"{{{UPDATES_NS}}}Size", "0") or 0),
            }
        )
    return sorted(packages, key=lambda p: p["name"])


def composer_installers():
    """Return one item per Composer installer, oldest version first.

    Every version is scanned on first start. After that only versions not yet
    marked scanned and the newest RESCAN_NEWEST_VERSIONS are, so an installer
    added to a recent version later is still found. A version is marked
    scanned once every installer it lists, other than those of excluded
    products, is in the posted set, so one whose post failed is fetched again
    next poll.

    A version whose lookup fails is skipped and fetched again next poll. If
    that happens on first start, the version is recorded in
    composer_unseeded, and its installers are added as already posted once
    a lookup succeeds, since it existed before the notifier did.
    """
    state = load_state()
    ordered = composer_versions()
    seeding = "composer" not in state
    if seeding:
        to_scan = ordered
    else:
        scanned = set(state.get("composer_scanned", []))
        recent = set(ordered[-RESCAN_NEWEST_VERSIONS:])
        to_scan = [v for v in ordered if v not in scanned or v in recent]
    unseeded = set(state.get("composer_unseeded", []))
    items, failed, fetched, empty, quiet = [], set(), set(), set(), []
    for version in to_scan:
        try:
            found = [
                {**p, "version": version, "feed": "installer"} for p in composer_packages(version)
            ]
        except Exception as e:
            log(f"composer: looking up {version} failed, will retry: {describe(e)}")
            failed.add(version)
            continue
        fetched.add(version)
        if not found:
            empty.add(version)
        elif version in unseeded and not seeding:
            quiet.extend(found)
        else:
            items.extend(found)
    if seeding and ordered and ordered[-1] in failed:
        raise RuntimeError(f"looking up the newest version {ordered[-1]} failed")
    with locked_state() as s:
        if seeding:
            unseeded |= failed
        s["composer_unseeded"] = sorted(unseeded - fetched)
        if quiet:
            s["composer"] = sorted(set(s["composer"]) | {composer_key(i) for i in quiet})
            empty |= {i["version"] for i in quiet}
        s["composer_scanned"] = sorted(set(s.get("composer_scanned", [])) | empty)
    return items


def catalog_installers():
    """Return the catalog's current general-release Composer installers.

    Betas are dropped here, never recorded, so one announces if it is later
    promoted. A build whose full version the installer feed has already
    announced is recorded without posting.
    """
    entries, page, pages = [], 1, 1
    while page <= pages:
        r = session.get(
            CATALOG_URL,
            params={"page": page, "downloadNonce": uuid.uuid4().hex},
            timeout=30,
        )
        r.raise_for_status()
        body = r.json()
        entries.extend(body["data"])
        pages = body["pagination"]["totalPages"]
        page += 1
    # A .nupkg is one of the in-app updater's own packages, not an installer.
    general = [
        e
        for e in entries
        if e.get("isBeta") is False
        and e["filename"].lower().startswith("composer")
        and not e["filename"].lower().endswith(".nupkg")
    ]
    items = [
        {
            "name": e["filename"],
            "version": e["metadata"]["fullVersion"],
            "size": e["fileSize"],
            "url": e["downloadUrl"],
            "feed": "in-app update",
            "os": e["metadata"].get("os"),
            "arch": e["metadata"].get("arch"),
        }
        for e in general
        if not excluded(e["filename"])
    ]
    with locked_state() as s:
        if "composer" in s:
            announced = {
                full_version(k.split("/", 1)[0]) for k in s["composer"] if "+Composer" in k
            }
            quiet = [i for i in items if i["version"] in announced]
            s["composer"] = sorted(set(s["composer"]) | {composer_key(i) for i in quiet})
        s.setdefault("composer_cards", {})
    excluded_versions = {
        (e.get("metadata") or {}).get("fullVersion") for e in general if excluded(e["filename"])
    }
    catalog_served["versions"] = {i["version"] for i in items}
    catalog_served["excluded"] = excluded_versions - {None}
    return items


def composer_items():
    """Return both feeds' items, oldest full version first.

    Either feed failing is logged and the other still runs, except before the
    first seed, when the installer feed must succeed so check() seeds from it.
    """
    try:
        items = composer_installers()
    except Exception as e:
        if "composer" not in load_state():
            raise
        log(f"composer: installer feed failed: {describe(e)}")
        items = []
    catalog_served["versions"] = None
    try:
        items += catalog_installers()
    except Exception as e:
        log(f"composer: in-app update feed failed: {describe(e)}")
    return sorted(items, key=lambda i: version_key(i["version"]))


def full_version(version):
    return version.removesuffix("+Composer").removesuffix("-res")


def composer_settle(state, items):
    posted = set(state.get("composer", []))
    keys = {}
    for i in items:
        if i["feed"] != "installer":
            continue
        keys.setdefault(i["version"], []).append(composer_key(i))
    done = {v for v, ks in keys.items() if all(k in posted for k in ks)}
    state["composer_scanned"] = sorted(set(state.get("composer_scanned", [])) | done)


def composer_key(item):
    return f"{item['version']}/{item['name']}"


def composer_product(name):
    product = re.match(r"Composer(?:[A-Z][a-z]+|[A-Z]+(?![a-z]))?", name)
    return product.group(0) if product else "Composer"


def excluded(name):
    return composer_product(name).lower() in COMPOSER_EXCLUDE_PRODUCTS


def in_app_products(items):
    return sorted({composer_product(i["name"]) for i in items if i["feed"] == "in-app update"})


def installer_label(item):
    name = item["name"]
    if not item.get("os"):
        return re.sub(r"^Composer(?=\w)", "Composer ", re.split(r"[-_]", name)[0])
    product = re.sub(r"^Composer(?=\w)", "Composer ", composer_product(name))
    details = ", ".join(filter(None, [item.get("arch"), os.path.splitext(name)[1]]))
    return f"{product} for {OS_NAMES.get(item['os'], item['os'])} ({details})"


def message_text(embeds):
    return sum(
        len(e.get("author", {}).get("name", ""))
        + len(e.get("title", ""))
        + len(e.get("description", ""))
        + len(e.get("footer", {}).get("text", ""))
        for e in embeds
    )


def fit_embeds(head, lines, tail):
    """Spread lines over as many embeds as one message allows.

    head (author, title, color) goes on the first embed and tail (footer,
    timestamp) on the last. Lines that would break Discord's limits are left
    out, with a closing line saying so, so the message is never refused.
    """
    for keep in range(len(lines), -1, -1):
        shown = lines[:keep]
        if keep < len(lines):
            shown.append("Some links were left out to fit Discord's size limit.")
        chunks = [[]]
        for line in shown:
            if chunks[-1] and len("\n".join(chunks[-1] + [line])) > EMBED_DESCRIPTION_MAX:
                chunks.append([])
            chunks[-1].append(line)
        embeds = [{"color": head["color"], "description": "\n".join(c)} for c in chunks]
        embeds[0] = {**head, **embeds[0]}
        embeds[-1] = {**embeds[-1], **tail}
        if (
            len(embeds) <= MESSAGE_EMBEDS_MAX
            and all(len(e["description"]) <= EMBED_DESCRIPTION_MAX for e in embeds)
            and message_text(embeds) <= MESSAGE_TEXT_MAX
        ):
            return embeds


def composer_embeds(version, installers, withdrawn=False):
    """Build a card; withdrawn replaces its in-app update links with a note."""
    feeds, lines = [], []
    for feed in ("installer", "in-app update"):
        members = [i for i in installers if i["feed"] == feed]
        if feed == "in-app update" and withdrawn:
            feeds.append(feed)
            lines.append("Control4 no longer offers this build through the in-app update.")
            continue
        if not members:
            continue
        feeds.append(feed)
        if feed == "in-app update":
            lines.append("Available through Composer's in-app update:")
        for i in sorted(members, key=installer_label):
            lines.append(
                f"**{installer_label(i)}**: [download]({i['url']}) ({i['size'] / 1e6:.0f} MB)"
            )
    head = {
        "author": {"name": "Control4 Composer"},
        "title": f"{version} ({', '.join(feeds)})",
        "color": COMPOSER_COLOR,
    }
    tail = {}
    if "in-app update" in feeds and not withdrawn:
        tail["footer"] = {"text": "In-app update links are refreshed automatically"}
        tail["timestamp"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return fit_embeds(head, lines, tail)


def composer_publish(label, members):
    """Post a build's card, or None if its tracked card exists for refresh to edit."""
    card = load_state().get("composer_cards", {}).get(label)
    if card and not composer_left_alone(label, card):
        r = session.get(f"{COMPOSER_WEBHOOK_URL}/messages/{card['id']}", timeout=30)
        if r.status_code != 404:
            r.raise_for_status()
            return None
    return post(COMPOSER_WEBHOOK_URL, composer_embeds(label, members))


def composer_track(state, label, members, message):
    cards = state.setdefault("composer_cards", {})
    installers = [i for i in members if i["feed"] == "installer"]
    if message is None:
        if label in cards:
            cards[label]["installers"] += installers
    elif any(i["feed"] == "in-app update" for i in members):
        cards[label] = {
            "id": message["id"],
            "installers": installers,
            "products": in_app_products(members),
        }


def composer_left_alone(version, card):
    """Whether this poll's refresh leaves a tracked card as it is.

    It does when the catalog was not read or served no general build, and when
    it serves the card's build only for excluded products its links are all for.
    """
    served, excluded_versions = catalog_served["versions"], catalog_served["excluded"]
    if served is None or not (served or excluded_versions):
        return True
    if version in served:
        return False
    return version in excluded_versions and all(
        excluded(p) for p in card.get("products", [])
    )


def composer_refresh(webhook, items, just_posted):
    """Edit every tracked card the catalog was read for this poll.

    A build the catalog still serves gets its current links. One it has
    stopped serving, while it serves some other general build, has its links
    withdrawn and is no longer tracked. A card whose in-app links are all for
    excluded products is left as it is while the catalog serves its build. A
    failed edit is retried next poll; a 404 means the card was deleted, so it
    is dropped without posting again.
    """
    cards = load_state().get("composer_cards", {})
    for version, card in cards.items():
        if version in just_posted or composer_left_alone(version, card):
            continue
        current = [i for i in items if i["feed"] == "in-app update" and i["version"] == version]
        withdrawn = not current
        embeds = composer_embeds(version, card["installers"] + current, withdrawn)
        try:
            edit(webhook, card["id"], embeds)
        except Exception as e:
            if getattr(getattr(e, "response", None), "status_code", None) != 404:
                log(f"composer: editing {version} failed, will retry next poll: {describe(e)}")
                continue
            log(f"composer: the {version} card was deleted, stopped tracking it")
        else:
            if not withdrawn:
                log(f"composer: refreshed the {version} card")
                with locked_state() as s:
                    tracked = s.get("composer_cards", {}).get(version)
                    if tracked and tracked["id"] == card["id"]:
                        tracked["products"] = in_app_products(current)
                continue
            log(f"composer: {version} is no longer offered, withdrew its links")
        with locked_state() as s:
            tracked = s.get("composer_cards", {})
            if tracked.get(version, {}).get("id") == card["id"]:
                del tracked[version]


def jailbreak_releases():
    """Return every published release, oldest first.

    All pages are fetched so `forget` works for any tag. Only the first page
    is conditional: a new release always lands on it.
    """
    accept = {"Accept": "application/vnd.github+json"}
    headers = dict(accept)
    if jailbreak_cache["etag"]:
        headers["If-None-Match"] = jailbreak_cache["etag"]
    r = session.get(
        f"https://api.github.com/repos/{JAILBREAK_REPO}/releases",
        params={"per_page": 100},
        headers=headers,
        timeout=30,
    )
    if r.status_code == 304:
        return jailbreak_cache["releases"]
    r.raise_for_status()
    etag = r.headers.get("ETag")
    found = r.json()
    while "next" in r.links:
        r = session.get(r.links["next"]["url"], headers=accept, timeout=30)
        r.raise_for_status()
        found.extend(r.json())
    releases = [rel for rel in found if not rel.get("draft") and not rel.get("prerelease")]
    releases.sort(key=lambda rel: rel.get("published_at") or "")
    jailbreak_cache.update(etag=etag, releases=releases)
    return releases


def release_tag(release):
    return release["tag_name"]


def jailbreak_embed(releases):
    release = releases[0]
    title = release.get("name") or release["tag_name"]
    assets = [
        f"**{a['name']}**: [download]({a['browser_download_url']})"
        for a in release.get("assets", [])
    ]
    author = {"name": JAILBREAK_REPO, "url": f"https://github.com/{JAILBREAK_REPO}"}
    if release.get("author", {}).get("avatar_url"):
        author["icon_url"] = release["author"]["avatar_url"]
    return {
        "author": author,
        "title": title,
        "url": release["html_url"],
        "color": JAILBREAK_COLOR,
        "description": "\n".join(assets) or "No release assets.",
    }


def describe(e):
    # requests errors embed the request URL, and a webhook URL holds its token.
    if isinstance(e, requests.RequestException):
        status = getattr(e.response, "status_code", None)
        if not status:
            return type(e).__name__
        reason = ""
        if 400 <= status < 500:
            try:
                body = e.response.json()
            except ValueError:
                body = None
            if isinstance(body, dict) and "message" in body:
                reason = ": " + json.dumps(body, separators=(",", ":"))[:500]
        return f"{type(e).__name__} {status}{reason}"
    return f"{type(e).__name__}: {e}"


def send(method, url, embeds, **kwargs):
    for _ in range(5):
        r = session.request(method, url, json={"embeds": embeds}, timeout=30, **kwargs)
        if r.status_code == 429:
            time.sleep(float(r.json().get("retry_after", 1)) + 0.5)
            continue
        r.raise_for_status()
        return r
    raise RuntimeError("Discord kept rate limiting the webhook")


def post(webhook, embeds):
    """Post a card and return the message Discord created."""
    return send("POST", webhook, embeds, params={"wait": "true"}).json()


def edit(webhook, message_id, embeds):
    send("PATCH", f"{webhook}/messages/{message_id}", embeds)


class Source(NamedTuple):
    name: str
    webhook: str
    fetch: Callable[[], list]
    key: Callable[[dict], str]
    group: Callable[[dict], str]
    publish: Callable[[str, list], Optional[dict]]
    settle: Optional[Callable[[dict, list], None]] = None
    track: Optional[Callable[[dict, str, list, dict], None]] = None
    refresh: Optional[Callable[[str, list, set], None]] = None


def check(source):
    """Fetch items oldest first and post the new ones, one message per group.

    With no state yet, post only the newest group and record the rest as seen.
    A group that publish returns no message for went onto a tracked card,
    which refresh then edits.
    """
    name, key, group = source.name, source.key, source.group
    try:
        items = source.fetch()
    except Exception as e:
        log(f"{name}: fetch failed: {describe(e)}")
        return
    with locked_state() as state:
        if name in state:
            seen = set(state[name])
            new = [i for i in items if key(i) not in seen]
        else:
            newest = group(items[-1]) if items else None
            new = [i for i in items if group(i) == newest]
            state[name] = sorted(key(i) for i in items if group(i) != newest)
            log(f"{name}: seeded {len(state[name])} older items, posting the newest")
        if source.settle:
            source.settle(state, items)
    groups, posted = {}, set()
    for item in new:
        groups.setdefault(group(item), []).append(item)
    for label, members in groups.items():
        try:
            message = source.publish(label, members)
        except Exception as e:
            log(f"{name}: posting {label} failed, will retry next poll: {describe(e)}")
            continue
        with locked_state() as state:
            state[name] = sorted(set(state.get(name, [])) | {key(i) for i in members})
            if source.settle:
                source.settle(state, items)
            if source.track:
                source.track(state, label, members, message)
        if message is None:
            log(f"{name}: added {len(members)} items to the {label} card")
            continue
        posted.add(label)
        log(f"{name}: posted {label} ({len(members)} items)")
    log(f"{name}: {len(items)} items, {len(groups)} to post")
    if source.refresh:
        source.refresh(source.webhook, items, posted)


def forget(source, target):
    """Drop matching entries from state so the next poll posts them again."""
    with locked_state() as state:
        dropped = forget_entries(state, source, target)
    for k in dropped:
        print(f"forgot {source} {k}")


def forget_entries(state, source, target):
    if source not in state:
        sys.exit(f"no {source} state in {STATE_FILE}")

    def matches(k):
        if k == target:
            return True
        if source != "composer" or "/" in target:
            return False
        return version_key(k.split("/", 1)[0]) == version_key(target)

    dropped = [k for k in state[source] if matches(k)]
    if not dropped:
        sys.exit(f"nothing in {source} state matches {target}")
    state[source] = [k for k in state[source] if k not in dropped]
    if source == "composer":
        versions = {k.split("/", 1)[0] for k in dropped}
        state["composer_scanned"] = [
            v for v in state.get("composer_scanned", []) if v not in versions
        ]
        cards = state.get("composer_cards", {})
        for v in versions:
            cards.pop(full_version(v), None)
    return dropped


def main():
    if sys.argv[1:2] == ["forget"]:
        if len(sys.argv) != 4 or sys.argv[2] not in ("composer", "jailbreak"):
            sys.exit("usage: notifier.py forget composer|jailbreak <version, tag or state entry>")
        forget(sys.argv[2], sys.argv[3])
        return
    if not COMPOSER_WEBHOOK_URL and not JAILBREAK_WEBHOOK_URL:
        sys.exit("set COMPOSER_WEBHOOK_URL and/or JAILBREAK_WEBHOOK_URL")
    sources = [
        Source(
            name="composer",
            webhook=COMPOSER_WEBHOOK_URL,
            fetch=composer_items,
            key=composer_key,
            group=lambda i: full_version(i["version"]),
            publish=composer_publish,
            settle=composer_settle,
            track=composer_track,
            refresh=composer_refresh,
        ),
        Source(
            name="jailbreak",
            webhook=JAILBREAK_WEBHOOK_URL,
            fetch=jailbreak_releases,
            key=release_tag,
            group=release_tag,
            publish=lambda tag, releases: post(JAILBREAK_WEBHOOK_URL, [jailbreak_embed(releases)]),
        ),
    ]
    sources = [s for s in sources if s.webhook]
    while True:
        for source in sources:
            try:
                check(source)
            except Exception as e:
                log(f"{source.name}: {describe(e)}")
        if ONCE:
            return
        time.sleep(POLL_INTERVAL + random.uniform(0, POLL_INTERVAL / 10))


if __name__ == "__main__":
    main()
