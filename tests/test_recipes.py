from pathlib import Path

import pytest
import yaml

from backup_ledger.common.errors import ConfigError
from backup_ledger.common.loader import load_config_text
from backup_ledger.common.recipes import expand_recipe, load_recipe, parse_recipe_file, recipes_dir

from .conftest import RECIPES, base_config

PG_PARAMS = {
    "db_host": "db",
    "db_user": "backup_ro",
    "password_env": "PG_BACKUP_PASSWORD",
    "pg_major": "17",
}
MYSQL_PARAMS = {"db_host": "db", "db_user": "backup_ro", "password_env": "MYSQL_BACKUP_PASSWORD"}


def job(recipe, params, **extra):
    raw = base_config()
    del raw["sources"]
    raw.update({"recipe": recipe, "params": params, **extra})
    return raw


def load(raw, recipes_directory=RECIPES):
    return load_config_text(yaml.safe_dump(raw), environ={}, recipes_directory=recipes_directory)


def errors_of(raw, **kwargs):
    with pytest.raises(ConfigError) as info:
        load(raw, **kwargs)
    return info.value.errors


def test_forgejo_postgres_expands():
    config = load(job("forgejo-postgres", {**PG_PARAMS, "database": "forgejo"}))
    db, data = config.sources
    assert (db.type, db.host, db.database, db.pg_major, db.format) == (
        "postgres",
        "db",
        "forgejo",
        17,
        "plain",
    )
    assert (data.type, data.path) == ("files", "/source/data")
    assert "gitea/log/**" in data.exclude
    assert config.recipe == "forgejo-postgres"
    assert "forgejo" in config.recipe_restore_notes


def test_forgejo_mysql_expands():
    config = load(job("forgejo-mysql", {**MYSQL_PARAMS, "flavor": "mariadb"}))
    db, data = config.sources
    assert (db.type, db.flavor, db.password_env) == ("mysql", "mariadb", "MYSQL_BACKUP_PASSWORD")
    assert data.type == "files"


def test_params_have_the_same_shape_in_both_recipes():
    pg = load_recipe("forgejo-postgres", RECIPES)
    my = load_recipe("forgejo-mysql", RECIPES)
    shared = {"db_host", "database", "db_user", "password_env", "data_path"}
    assert shared <= set(pg.params) and shared <= set(my.params)
    assert "pg_major" in pg.params


def test_recipes_say_they_are_unverified():
    for name in ("forgejo-postgres", "forgejo-mysql"):
        assert "UNVERIFIED" in (RECIPES / f"{name}.yml").read_text()


def test_overrides_merge_maps_and_replace_lists():
    raw = job(
        "forgejo-postgres",
        PG_PARAMS,
        overrides={
            "data": {"exclude": ["only/**"], "one_file_system": False},
            "db": {"format": "custom"},
        },
    )
    db, data = load(raw).sources
    assert data.exclude == ["only/**"]  # list replaced, not appended
    assert data.one_file_system is False
    assert data.path == "/source/data"  # untouched fields of the map survive
    assert db.format == "custom"
    assert db.host == "db"


def test_extra_exclude_override_adds_to_the_recipe_excludes():
    base = load(job("forgejo-postgres", PG_PARAMS)).sources[1].exclude
    raw = job("forgejo-postgres", PG_PARAMS, overrides={"data": {"extra_exclude": ["custom/**"]}})
    data = load(raw).sources[1]
    assert data.exclude == [*base, "custom/**"]
    assert data.extra_exclude == []


def test_forgejo_recipes_exclude_root_owned_ssh_host_keys():
    for name, params in (("forgejo-postgres", PG_PARAMS), ("forgejo-mysql", MYSQL_PARAMS)):
        config = load(job(name, params))
        assert "ssh/**" in config.sources[1].exclude
        assert "host key" in config.recipe_restore_notes
        assert ".ssh" in config.recipe_restore_notes


def test_override_for_unknown_source_errors():
    errors = errors_of(job("forgejo-postgres", PG_PARAMS, overrides={"nope": {"x": 1}}))
    assert any("overrides.nope" in e and "no source named 'nope'" in e for e in errors)


def test_missing_required_param_errors_naming_it():
    params = {k: v for k, v in PG_PARAMS.items() if k != "pg_major"}
    assert any(
        "params.pg_major" in e and "requires" in e
        for e in errors_of(job("forgejo-postgres", params))
    )


def test_unknown_param_errors_naming_it():
    errors = errors_of(job("forgejo-postgres", {**PG_PARAMS, "colour": "red"}))
    assert any("params.colour" in e for e in errors)


def test_unknown_recipe_errors():
    assert any("no recipe named 'nope'" in e for e in errors_of(job("nope", {})))


def test_recipe_name_cannot_traverse():
    assert any("not a valid recipe name" in e for e in errors_of(job("../secrets", {})))


def test_params_without_recipe_errors(cfg):
    cfg["params"] = {"a": "b"}
    with pytest.raises(ConfigError) as info:
        load(cfg)
    assert "params" in info.value.errors[0]


def test_extra_sources_are_appended():
    extra = [{"name": "export", "type": "command", "run": "/s.sh"}]
    names = [s.name for s in load(job("forgejo-postgres", PG_PARAMS, sources=extra)).sources]
    assert names == ["db", "data", "export"]


def test_extra_source_name_collision_errors():
    extra = [{"name": "data", "type": "files", "path": "/other"}]
    errors = errors_of(job("forgejo-postgres", PG_PARAMS, sources=extra))
    assert any("sources.data" in e and "collides" in e for e in errors)


def test_expanded_config_is_validated_like_a_hand_written_one():
    errors = errors_of(job("forgejo-postgres", {**PG_PARAMS, "pg_major": "12"}))
    assert any(e.startswith("sources.db.pg_major") for e in errors)
    errors = errors_of(job("forgejo-postgres", {**PG_PARAMS, "password_env": "hunter2/x"}))
    assert any("name* of an environment variable" in e for e in errors)


def test_substitution_only_touches_strings(tmp_path):
    (tmp_path / "t.yml").write_text(
        "name: t\ndescription: d\nparams: {p: x}\nsources:\n"
        "  - {name: a, type: files, path: '${p}/data', follow_symlinks: false}\n"
    )
    raw = {"recipe": "t", "params": {"p": "/mnt"}}
    expanded = expand_recipe(raw, tmp_path)
    assert expanded["sources"] == [
        {"name": "a", "type": "files", "path": "/mnt/data", "follow_symlinks": False}
    ]


def test_unknown_param_in_recipe_text_errors(tmp_path):
    (tmp_path / "t.yml").write_text(
        "name: t\ndescription: d\nsources:\n  - {name: a, type: files, path: '${nope}'}\n"
    )
    with pytest.raises(ConfigError) as info:
        expand_recipe({"recipe": "t"}, tmp_path)
    assert "nope" in info.value.errors[0]


def test_recipe_dir_override(monkeypatch, tmp_path):
    monkeypatch.setenv("BL_RECIPES_DIR", str(tmp_path))
    assert recipes_dir() == tmp_path


@pytest.mark.config_validation
@pytest.mark.parametrize("path", sorted(RECIPES.glob("*.yml")), ids=lambda p: p.name)
def test_every_recipe_expands_with_its_example_params(path: Path):
    recipe = parse_recipe_file(path, expected_name=path.stem)
    required = {k for k, v in recipe.params.items() if v is None}
    assert required <= set(recipe.example_params), "example_params must fill every required param"
    raw = base_config()
    del raw["sources"]
    raw.update({"recipe": recipe.name, "params": dict(recipe.example_params)})
    config = load(raw)
    assert config.recipe == recipe.name
    assert config.sources


FORGEJO_DATA_TREE = [
    "gitea/conf/app.ini",
    "gitea/jwt/private.pem",
    "gitea/queues/common/000001.log",
    "gitea/indexers/issues.bleve/index_meta.json",
    "gitea/log/gitea.log",
    "gitea/tmp/upload/x",
    "gitea/avatars/a.png",
    "gitea/attachments/ab/cd/file",
    "gitea/home/.gitconfig",
    "git/repositories/alice/app.git/HEAD",
    "git/repositories/alice/app.git/objects/pack/p.pack",
    "git/lfs/ab/cd/obj",
    "git/.ssh/authorized_keys",
    "ssh/ssh_host_ed25519_key",
]
FORGEJO_EXCLUDED = {
    "gitea/queues/common/000001.log",
    "gitea/indexers/issues.bleve/index_meta.json",
    "gitea/log/gitea.log",
    "gitea/tmp/upload/x",
    "ssh/ssh_host_ed25519_key",
}


@pytest.mark.parametrize(
    ("recipe", "params"), [("forgejo-postgres", PG_PARAMS), ("forgejo-mysql", MYSQL_PARAMS)]
)
def test_forgejo_excludes_match_the_official_data_dir_layout(recipe, params, tmp_path):
    from backup_ledger.agent.sources.files import FilesPrimitive
    from backup_ledger.agent.sources.files import is_excluded as excluded

    data = next(s for s in load(job(recipe, params)).sources if s.type == "files")
    for rel in FORGEJO_DATA_TREE:
        path = tmp_path / "src" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")

    # The matcher, file by file (a file is excluded if it or a parent directory is).
    def is_out(rel: str) -> bool:
        parts = rel.split("/")
        return any(
            excluded("/".join(parts[: i + 1]), i + 1 < len(parts), data.exclude)
            for i in range(len(parts))
        )

    assert {r for r in FORGEJO_DATA_TREE if is_out(r)} == FORGEJO_EXCLUDED
    assert not is_out("gitea/conf/app.ini")

    # And through the real collector.
    import logging

    from backup_ledger.agent.sources.base import SourceContext

    staging = tmp_path / "staging"
    staging.mkdir()
    ctx = SourceContext(job="j", run_id="r", environ={}, log=logging.getLogger("t"))
    cfg = data.model_copy(update={"path": str(tmp_path / "src")})
    res = FilesPrimitive().collect(cfg, staging, ctx)
    assert {f.path for f in res.files} == set(FORGEJO_DATA_TREE) - FORGEJO_EXCLUDED
    assert not (staging / "gitea" / "log").exists()


def test_komodo_expands_and_is_unverified():
    raw = job("komodo", {})
    db, keys = load(raw).sources
    assert (db.type, db.path, db.select_type, db.complete_marker, db.max_age) == (
        "dir",
        "/source/backups",
        "dir",
        "COMPLETE",
        36 * 3600,
    )
    assert db.include == "????-??-??_??-??-??"
    assert (keys.type, keys.path) == ("files", "/source/keys")
    assert "UNVERIFIED" in (RECIPES / "komodo.yml").read_text()
    assert "km database restore" in load(raw).recipe_restore_notes


def test_komodo_params_can_be_overridden():
    config = load(job("komodo", {"backups_path": "/b", "keys_path": "/k", "max_age": "48h"}))
    db, keys = config.sources
    assert (db.path, db.max_age, keys.path) == ("/b", 48 * 3600, "/k")
