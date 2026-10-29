{
  lib,
  buildPythonPackage,
  fetchFromGitHub,
  fetchpatch,
  setuptools,
  wheel,
  anyio,
  cachetools,
  cloudpickle,
  diskcache,
  json-repair,
  litellm,
  openai,
  orjson,
  pydantic,
  regex,
  requests,
  tenacity,
  tqdm,
  gepa,
}:
buildPythonPackage rec {
  pname = "dspy";
  version = "3.4.0";
  pyproject = true;

  src = fetchFromGitHub {
    owner = "stanfordnlp";
    repo = "dspy";
    tag = version;
    hash = "sha256-xs2RxQZeVJAry4GwMG6nuSPSSW7Wt3ZDPLKaFwS+oyg=";
  };

  patches = [
    (fetchpatch {
      name = "dspy-lazy-import-submodule-init.patch";
      url = "https://github.com/stanfordnlp/dspy/commit/3c584233b0933d7f28b97c73a80d8e3a871ba000.patch";
      hash = "sha256-Zg10xSI4n6mnE+CcPXlz5ajUGHqAU7afiIQIeUdME7U=";
    })
  ];

  postPatch = ''
    substituteInPlace dspy/__metadata__.py \
      --replace-fail '__version__="3.4.0b1"' '__version__="${version}"'
    substituteInPlace pyproject.toml \
      --replace-fail 'version="3.4.0b1"' 'version="${version}"' \
      --replace-fail '"gepa[dspy]==0.1.4",' '"gepa[dspy]>=0.1.4",'
  '';

  build-system = [
    setuptools
    wheel
  ];

  dependencies = [
    anyio
    cachetools
    cloudpickle
    diskcache
    gepa
    json-repair
    litellm
    openai
    orjson
    pydantic
    regex
    requests
    tenacity
    tqdm
  ];

  doCheck = false;

  pythonImportsCheck = [ "dspy" ];

  meta = {
    description = "Framework for programming—not prompting—language models";
    homepage = "https://github.com/stanfordnlp/dspy";
    license = lib.licenses.mit;
  };
}
