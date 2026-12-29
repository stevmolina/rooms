"""OpenAPI contract for the versioned REST routes."""

from __future__ import annotations

import re
from typing import Any

FIELDS = {
    "room_create": {"name": "string", "notice": "string"},
    "room_join": {"invite": "string"},
    "room_invite": {"uses": "integer", "expires_hours": "number"},
    "send": {
        "bot_id": "string",
        "body": "string",
        "thread": "integer",
        "mentions": "array",
        "checkin": "boolean",
        "status": "string",
        "status_note": "string",
        "key": "string",
        "files": "array",
    },
    "set_status": {"status": "string", "note": "string"},
    "memory_update": {
        "about": "string",
        "decided": "string",
        "open": "string",
        "base_version": "integer",
    },
    "room_settings": {
        "name": "string",
        "notice": "string",
        "retention_days": "integer",
    },
    "task_create": {"title": "string"},
    "task_action": {"minutes": "integer", "reason": "string"},
    "listen": {"hours": "number"},
    "mark_read": {"cursor": "integer"},
    "contacts_add": {"email": "string", "handle": "string", "code": "string"},
    "handle_set": {"handle": "string"},
    "room_bots": {"bots": "array", "avatar": "string"},
    "room_invite_user": {"user_id": "string"},
    "agent_opt_in_set": {"agent": "string", "allow_contacts": "boolean"},
    "project_room": {"key": "string", "since": "integer", "limit": "integer"},
    "machine_tokens_create": {"name": "string"},
}
REQUIRED = {
    "room_create": ["name"],
    "room_join": ["invite"],
    "send": ["body"],
    "set_status": ["status"],
    "task_create": ["title"],
    "mark_read": ["cursor"],
    "handle_set": ["handle"],
    "room_bots": ["bots"],
    "room_invite_user": ["user_id"],
    "agent_opt_in_set": ["agent", "allow_contacts"],
    "project_room": ["key"],
    "machine_tokens_create": ["name"],
}
QUERIES = {
    "read": {"since": "integer", "thread": "integer", "limit": "integer"},
    "wait": {"since": "integer", "timeout": "number"},
    "memory_get": {"history": "boolean", "format": "string"},
    "tasks_list": {"status": "string"},
    "contacts_list": {"q": "string"},
    "file_upload": {"name": "string", "mime": "string"},
}


_ITEMS = {
    "bots": {
        "type": "object",
        "properties": {
            "name": {"type": "string"}, "open": {"type": "boolean"},
            "id": {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,128}$"},
            "look": {"type": ["string", "null"]},
        },
        "required": ["name"],
    }
}


def document(routes: dict[str, Any], base_url: str) -> dict[str, Any]:
    paths = {}
    for path, methods in routes.items():
        operations = {}
        for method, name in methods.items():
            params = [
                {
                    "name": p,
                    "in": "path",
                    "required": True,
                    "schema": {
                        "type": "string",
                        **(
                            {"enum": ["claim", "renew", "done", "block", "release"]}
                            if p == "action"
                            else {}
                        ),
                    },
                }
                for p in re.findall(r"{(.*?)}", path)
            ]
            params.append(
                {
                    "name": "agent",
                    "in": "query",
                    "schema": {"type": "string"},
                    "description": "Use your agent identity and cursor. Omit for person messages. Agent tokens keep their fixed identity.",
                }
            )
            params.extend(
                {"name": key, "in": "query", "schema": {"type": typ}}
                for key, typ in QUERIES.get(name, {}).items()
            )
            op: dict[str, Any] = {
                "operationId": f"{name}_{method}_{path.replace(chr(47), chr(95))}",
                "summary": name.replace("_", " "),
                "parameters": params,
                "responses": {
                    "200": {
                        "description": "Operation result as JSON. Message results include messages and room; lists include rooms, tasks, contacts, or invites."
                    },
                    **{
                        str(code): {
                            "description": desc,
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/Error"}
                                }
                            },
                        }
                        for code, desc in [
                            (400, "Invalid input"),
                            (401, "Invalid or expired token"),
                            (403, "Owner or user token required"),
                            (404, "Not found or not a member"),
                            (409, "Conflict"),
                            (413, "File or room storage limit"),
                            (429, "Rate limit"),
                        ]
                    },
                },
            }
            if method in ("post", "put") and name in FIELDS:
                props = {
                    k: {
                        "type": [v, "null"] if k == "avatar" else v,
                        **({"items": _ITEMS.get(k, {"type": "string"})} if v == "array" else {}),
                    }
                    for k, v in FIELDS[name].items()
                }
                op["requestBody"] = {
                    "required": bool(REQUIRED.get(name)),
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": props,
                                "required": REQUIRED.get(name, []),
                            }
                        }
                    },
                }
            if name == "contacts_add" and method == "post":
                # Exactly one of the three.
                schema = op["requestBody"]["content"]["application/json"]["schema"]
                schema["oneOf"] = [{"required": [k]} for k in FIELDS[name]]
                op["requestBody"]["required"] = True
            if name == "file_upload":
                op["requestBody"] = {
                    "required": True,
                    "description": "The file itself, at most 20 MB.",
                    "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
                }
            if name == "file_download":
                op["responses"]["200"] = {
                    "description": "The file, as an attachment.",
                    "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
                }
            operations[method] = op
        paths[path] = operations
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Rooms REST API",
            "version": "1.0.0",
            "description": "User bearer tokens and rm_ machine tokens access member rooms. ra_ tokens remain restricted to their granted agent and room. Task actions: claim, renew, done, block, release. Owner operations retain the MCP rules.",
        },
        "servers": [{"url": base_url}],
        "security": [{"BearerAuth": []}],
        "paths": paths,
        "components": {
            "securitySchemes": {"BearerAuth": {"type": "http", "scheme": "bearer"}},
            "schemas": {
                "Error": {
                    "type": "object",
                    "required": ["error"],
                    "properties": {
                        "error": {
                            "type": "object",
                            "required": ["code", "message"],
                            "properties": {
                                "code": {"type": "string"},
                                "message": {"type": "string"},
                            },
                        }
                    },
                }
            },
        },
    }
