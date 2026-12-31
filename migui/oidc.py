"""Read-only source Keystone lookup. Run with the migrate venv, never the web process."""
import json
import os
import re
import sys
from urllib.parse import quote


def addresses(identity, project_id, protocol, idp):
    """Join explicit project group grants to literal email lists in active federation rules."""
    if not project_id:
        raise ValueError("missing source project ID")

    def rows(path, key, params):
        response = identity.get(path, params=params)
        response.raise_for_status()
        data = response.json()
        if data.get("truncated") or (data.get("links") or {}).get("next"):
            raise ValueError("incomplete Keystone list")
        return data[key]

    groups = {}
    for role in rows("/role_assignments", "role_assignments",
                     {"scope.project.id": project_id, "include_names": "true"}):
        scope = role.get("scope") or {}
        group = role.get("group") or {}
        if ((scope.get("project") or {}).get("id") == project_id and group.get("id")
                and "OS-INHERIT:inherited_to" not in scope):
            groups[group["id"]] = group
    if not groups:
        return {}

    def matches(ref, group):
        if ref.get("id"):
            return ref["id"] == group["id"]
        domain = ref.get("domain") or {}
        actual = group.get("domain") or {}
        if not ref.get("name") or ref["name"] != group.get("name"):
            return False
        if domain.get("id"):
            return domain["id"] == actual.get("id")
        name = domain.get("name")
        if not isinstance(name, str) or not name:
            return False
        if name == actual.get("name"):
            return True
        # Some deployments report "default" for the domain named "Default" in rules.
        # Only allow this alias on the known default domain, never across tenant domains.
        return (actual.get("id") == "default" and name.casefold() == "default"
                and str(actual.get("name")).casefold() == "default")

    base = "/OS-FEDERATION/identity_providers"
    if idp:
        response = identity.get(base + "/" + quote(idp, safe=""))
        response.raise_for_status()
        providers = [response.json()["identity_provider"]]
    else:
        providers = rows(base, "identity_providers", {})
    mapping_ids = set()
    for provider in providers:
        if provider.get("enabled") is not True or (idp and provider["id"] != idp):
            continue
        path = base + "/" + quote(provider["id"], safe="") + "/protocols"
        for entry in rows(path, "protocols", {}):
            if entry["id"] == protocol:
                mapping_ids.add(entry["mapping_id"])

    recipients = {}
    for mapping_id in sorted(mapping_ids):
        response = identity.get("/OS-FEDERATION/mappings/" + quote(mapping_id, safe=""))
        response.raise_for_status()
        for rule in response.json()["mapping"]["rules"]:
            refs = [item["group"] for item in rule["local"] if isinstance(item.get("group"), dict)]
            matched = {gid: {"id": gid, "name": group.get("name")} for gid, group in groups.items()
                       if any(matches(ref, group) for ref in refs)}
            if not matched:
                continue
            # A rule is a conjunction. Do not flatten extra predicates, regexes or exclusions
            # into an unrestricted mailing list. Unconditional claim captures are harmless.
            conditions = [c for c in rule["remote"] if set(c) - {"type", "regex"}]
            if len(conditions) != 1:
                continue
            condition = conditions[0]
            if (condition.get("type") not in ("OIDC-preferred_username", "OIDC-email")
                    or condition.get("regex") or set(condition) - {"type", "any_one_of", "regex"}
                    or not isinstance(condition.get("any_one_of"), list)):
                continue
            for value in condition["any_one_of"]:
                if isinstance(value, str) and "@" in value and not re.search(r"[{}*]", value):
                    recipients.setdefault(value, {}).update(matched)
    return {email: list(by_id.values()) for email, by_id in recipients.items()}


def main():
    from migratetool import clouds, config
    cfg = config.load()
    args = sys.argv[1:]
    preview = len(args) == 2 and args[0] == "--preview"
    if preview:
        settings = config.parse_conf_file(cfg.conf_path)
        args = [args[1], settings.get("MIG_ALERT_OPENID_PROTOCOL", ("",))[0] or "openid",
                settings.get("MIG_ALERT_OPENID_IDP", ("",))[0]]
    source = clouds.Cloud("source", cfg.SRC_RC, "", clouds.base_env(cfg))
    env = source.env()
    os.environ.clear()
    os.environ.update(env)
    import openstack
    with openstack.connect() as conn:
        found = addresses(conn.identity, *args)
    if preview:
        # Apply the same address validation, limit and deduplication as the runner.
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from migui.common import check_recipients
        emails = check_recipients({"emails": list(found)})["emails"]
        print("OpenID recipients:", len(emails))
        for email in emails:
            print(email)
    else:
        print(json.dumps(found))


if __name__ == "__main__":
    main()
