# Database diagram

`Docs/Database/New_schema.png` is generated from the Django models. The generator is [django-extensions](https://django-extensions.readthedocs.io/en/latest/graph_models.html) `graph_models`. Rendering uses `pydot` and the Graphviz `dot` binary. Both Python packages are in `requirements.txt`. The image installs Graphviz in `Dockerfile`.

The picture includes `accounts`, `chat`, and `fools` only. Django’s own tables are omitted with `-X`: `ContentType`, `Session`, `LogEntry`, `Permission`, and `Group`. `Permission` and `Group` still attach to `User` through `AbstractUser`, so they must stay in `-X` even though those apps are not listed. `AbstractUser`, `AbstractBaseUser`, and `PermissionsMixin` are also listed in `-X`: `--no-inheritance` only drops the inheritance arrow, and `graph_models` still draws those classes as boxes. `--arrow-shape crow` draws the foreign keys as crow’s-foot links. `--pydot` is required: without it the command looks for `pydotplus`, which this project does not install.

Run this from the repository root. The `web` service mounts the project at `/app`, so the file lands in the repository root.

```bash
docker compose run --rm web python manage.py graph_models accounts chat fools -X ContentType,Session,LogEntry,Permission,Group,AbstractUser,AbstractBaseUser,PermissionsMixin --no-inheritance --arrow-shape crow --dot -o Docs/Database/New_schema.dot
```

`graph_models` writes a white page. The checked-in `New_schema.png` has a transparent background instead. After the `.dot` file is written, add `bgcolor="transparent"` inside the `digraph` and render it:

```bash
dot -Tpng Docs/Database/New_schema.dot -o Docs/Database/New_schema.png
```

If the `web` container is already up, `docker compose exec web` can replace `docker compose run --rm web`. Rerun both steps after model changes. They overwrite `Docs/Database/New_schema.png`.
