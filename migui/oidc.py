"""Read-only source Keystone lookup. Run with the migrate venv, never the web process."""
import json
import os
import sys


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
    emails = []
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
                emails.append(user["email"])
                break
    return emails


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
