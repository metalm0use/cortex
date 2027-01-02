---
schema_version: 1
tags:
  - "devops"
  - "docker"
  - "containers"
  - "security"
topics:
  - "docker compose"
  - "komodo stacks"
  - "traefik labels"
  - "dockerfile hardening"
status: seed
created: 2026-06-07
updated: 2026-12-28
sources:
  - "https://github.com/affaan-m/ECC/blob/main/skills/docker-patterns/SKILL.md"
  - "project owner Docker Compose preferences, captured 2026-06-07"
source_count: 2
aliases:
  - "docker"
  - "docker compose"
  - "komodo"
  - "traefik"
  - "dockerfile security"
skill_id: devops/docker-patterns
summary: "Make Compose stacks conform to the house shape: Komodo env layering, Traefik labels, named volumes, least privilege."
model_role: reference
depends_on: []
related:
  - meta/contributing
review_status: human-noted
reviewed_by:
  - "project owner"
expertise_domain:
  - "docker compose"
  - "container operations"
confidence: low
reviewed_at: 2026-06-07
---


# Docker Patterns

<!-- learned: 2026-06 | project: cortex-skill-import | model: thinking-model -->

Use this skill when writing or reviewing a Compose stack or Dockerfile, so that
it matches the other stacks. It holds house choices, not a Docker tutorial.

## House shape

- The file is `compose.yaml`. A service is reached by others by its service name.
- Each service that reads configuration has `env_file`, also when a variable is
  listed under `environment` with `${VAR}`.
- Persistent data goes in a named volume. For a host path, keep the named volume
  and set `driver_opts` (`type: none`, `o: bind`, `device: ${DATA_ROOT}/name`).
  Bind mounts are for source and config files people edit.
- Publish no host port that only other containers need; if only the host must
  reach it, bind `127.0.0.1`. A web app routed by traefik-kop does publish one
  (see "Traefik labels").
- `restart: unless-stopped`, `security_opt: ["no-new-privileges:true"]`. Add
  `cap_drop: ["ALL"]`, `read_only: true` and `tmpfs` when the app allows it.
- A health check that exercises the real service. Pin image versions.

## Komodo stacks: env layering

<!-- learned: 2026-06 | project: komodo-stacks | model: thinking-model -->

Komodo writes `.env.komodo` onto the host at deploy time. Commit what is not
secret in `.env`, gitignore the overlay, and commit `.env.komodo.example` with
its keys. `required: false` lets the stack run without the overlay.

```yaml
services:
  app:
    env_file:
      - path: .env          # committed, no secrets, loaded first
        required: true
      - path: .env.komodo   # gitignored: secrets and host values, overrides
        required: false
```

- Only `.env` feeds `${VAR}` in the Compose file itself. A value that lives only
  in the overlay reaches the container, not the substitution.
- Komodo may commit to `.env` itself: pull before editing it.

## Traefik labels (owner standard)

<!-- learned: 2026-07 | project: remote-access-gateway | model: thinking-model -->

When a Compose service should be reachable through the Traefik ingress,
declare the route with labels on the service. Use this label block as the default shape whenever creating such a service:

```yaml
services:
  myapp:
    labels:

      # Traefik - General Configuration
      traefik.enable: true
      traefik.http.services.myapp.loadbalancer.server.port: 3000

      # Traefik - Routers
      traefik.http.routers.myapp-secure.service: myapp
      traefik.http.routers.myapp-secure.entrypoints: https
      traefik.http.routers.myapp-secure.rule: Host(`myapp.$DOMAIN`)
      traefik.http.routers.myapp-secure.tls: true
      traefik.http.routers.myapp-secure.tls.certresolver: default
```

Which port goes in the label depends on how Traefik reaches the service:

<!-- learned: 2026-12 | project: komodo-stacks | model: human-mediated -->

- **Through traefik-kop** (the owner's way, for stacks Traefik reaches over
  Redis): publish a host port that no other stack on that host uses, and put
  **that published port** in the label. `6080:7080` takes `server.port: 6080`.
  Do not "correct" it to the container port.
  [traefik-kop](https://github.com/jittering/traefik-kop) passes the number
  through unchanged, unless it is also a published *container* port of that
  service; then it follows that mapping instead. Never bind such a port to
  `127.0.0.1`, or Traefik on another host cannot reach it.
- **Over a shared Docker network** with Traefik: publish nothing and put the
  container's port in the label.

Conventions:

- One named Traefik **service** per container, with
  `loadbalancer.server.port` always set, chosen as above (it cannot be
  inferred reliably when the container exposes several).
- Router named `<name>-secure`, bound to the `https` entrypoint with
  `tls: true` and `tls.certresolver: default` — no plain-HTTP router;
  the proxy handles redirect.
- Host rule uses `$DOMAIN` from the env file rather than a hardcoded
  domain, keeping the Compose file portable across environments.
- `traefik.enable: true` is required per service (the proxy runs with
  `exposedByDefault: false`).
- With the Docker provider alone, Traefik must share a network and host with
  the container. traefik-kop is what carries labels from other hosts.

## Exposure through a proxy or tunnel

- On a shared network the proxy reaches the app by name. When that
  network belongs to another stack, mark it `external: true`; on a container with
  several networks, set `traefik.docker.network`.
- TLS ends at the proxy; the app speaks plain HTTP on its internal port.
- Admin and setup pages stay off the public path.
- Tunnels and CDNs cap request size (Cloudflare Free and Pro: 100 MB), so large
  uploads must be chunked. HTTP tunnels carry no UDP or raw TCP.

## Dockerfiles

Multi-stage, a `.dockerignore` from the start, a pinned base image, a non-root
user in the final stage, and no secret in `ENV` or any layer.

## Done

`docker compose config` is clean, a fresh build starts, services resolve each
other by name, and one request works over the path users will take.
`docker compose down -v` deletes named volumes: never run it to "clean up".

## Human Review Notes

<!-- learned: 2026-06 | project: cortex-docker-preferences | model: human-mediated -->

- 2026-06-07 | status: human-noted | confidence: low | kind: preference | reviewer: project owner | domain: docker compose, container operations
  Prefer the current Compose file name `compose.yaml`, include `env_file`
  even when variables are also listed explicitly under `environment`, and
  prefer first-party named volumes for persistent service data. Named
  volumes may use local-driver bind options when data must live on a
  specific compliant host drive. This is captured as owner preference and
  operational style, not as independent certification of Docker behavior.
