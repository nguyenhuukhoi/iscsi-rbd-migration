"""Read-only source Keystone lookup. Run with the migrate venv, never the web process."""
import json
import os
import sys
import re
import time


def addresses(identity, project_id, protocol, idp):
    if not project_id:
        raise ValueError("missing source project ID")

    def rows(path, key, params):
        response = identity.get(path, params=params)
        response.raise_for_status()
        data = response.json()
        if data.get("truncated") or (data.get("links") or {}).get("next"):
            raise ValueError("incomplete Keystone list")
        return data[key]

    filters = {"protocol_id": protocol}
    if idp:
        filters["idp_id"] = idp
    recipients = {}
    groups = {}
    started = time.monotonic()
    for user in rows("/users", "users", filters):
        if user.get("enabled") is not True or not user.get("email"):
            continue
        uid = user["id"]
        # Query by user too. Keystone expands that user's non-expired federated
        # memberships here, whereas listing all members of a group can miss them.
        params = {"user.id": uid, "scope.project.id": project_id, "effective": "true"}
        for role in rows("/role_assignments", "role_assignments", params):
            if ((role.get("user") or {}).get("id") == uid and
                    ((role.get("scope") or {}).get("project") or {}).get("id") == project_id and
                    (role.get("links") or {}).get("membership")):
                # Only groups that grant this user a role on this project belong in the log.
                # Never follow the URL returned by Keystone. Extract the group ID only.
                member = str(role["links"]["membership"])
                match = re.search(r"/groups/([A-Za-z0-9_-]+)/users/([^/?#]+)/?(?:[?#].*)?$", member)
                bucket = recipients.setdefault(user["email"], {})
                if match and match[2] == uid:
                    gid = match[1]
                    bucket[gid] = groups.setdefault(gid, {"id": gid, "name": None})

    # Names are optional. Prefer dispatching with IDs if the lookup budget is nearly spent.
    deadline = min(started + 38, time.monotonic() + 4)
    for gid, group in groups.items():
        if time.monotonic() >= deadline:
            break
        try:
            response = identity.get("/groups/" + gid, timeout=2)
            response.raise_for_status()
            record = response.json()["group"]
            if record.get("id") == gid and isinstance(record.get("name"), str):
                group["name"] = record["name"]
        except Exception:
            # Group read permission is independent of role assignment visibility.
            continue
    return {email: list(by_id.values()) for email, by_id in recipients.items()}


def main():
    from migratetool import clouds, config
    cfg = config.load()
    source = clouds.Cloud("source", cfg.SRC_RC, "", clouds.base_env(cfg))
    env = source.env()
    os.environ.clear()
    os.environ.update(env)
    import openstack
    with openstack.connect() as conn:
        print(json.dumps(addresses(conn.identity, *sys.argv[1:])))


if __name__ == "__main__":
    main()
