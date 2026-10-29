{
  fetchFromGitHub,
  fetchNpmDeps,
  nodejs_24,
  python3,
  runCommand,
}:
let
  artifacts = ./.;
  manifest = builtins.fromJSON (builtins.readFile ./artifact-manifest.json);
  source = fetchFromGitHub {
    owner = "decentraland";
    repo = "js-sdk-toolchain";
    rev = manifest.source_revision;
    hash = "sha256-vlwwXY/mDO/A/eq8XTuuzXyUx40v5VYLK3b5T1zqD+Y=";
  };
  cache = fetchNpmDeps {
    name = "js-sdk-toolchain-union-npm-deps-ab46c81";
    src = ./alias;
    hash = manifest.npmDepsHash;
    fetcherVersion = manifest.npmDepsFetcherVersion;
  };
  checkedCache =
    runCommand "js-sdk-toolchain-union-cache-checked-ab46c81"
      {
        nativeBuildInputs = [
          python3
          nodejs_24
        ];
      }
      ''
        set -euo pipefail
        test "$(node --version)" = "v${manifest.generator.node_version}"
        test "$(npm --version)" = "${manifest.generator.npm_version}"
        python - ${artifacts} <<'PY'
        import hashlib, json, pathlib, sys
        root = pathlib.Path(sys.argv[1])
        manifest = json.loads((root / "artifact-manifest.json").read_text())
        for name, expected in manifest["files"].items():
            actual = hashlib.sha256((root / name).read_bytes()).hexdigest()
            if actual != expected:
                raise SystemExit(f"artifact identity mismatch: {name}")
        PY
        python ${./cache_contract.py} build-alias \
          --contract ${./source-contract.json} --source ${source} \
          --artifacts ${artifacts} --output generated-alias
        cmp generated-alias/package.json ${./alias/package.json}
        cmp generated-alias/package-lock.json ${./alias/package-lock.json}
        python ${./cache_contract.py} verify-installs \
          --contract ${./source-contract.json} --source ${source} \
          --artifacts ${artifacts} --cache ${cache} --npm ${nodejs_24}/bin/npm
        mkdir -p "$out"
        ln -s ${cache} "$out/cache"
        cp ${./artifact-manifest.json} "$out/artifact-manifest.json"
      '';
in
{
  inherit cache checkedCache;
}
