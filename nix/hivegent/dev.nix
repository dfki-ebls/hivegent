# The development stack, run from the root of the repository with the dev
# shell's environment: the backend of the synced virtual environment as
# `hivegent dev` with reloading, with the models of pythia on vLLM.
# The dev shell reads these settings, while the devcontainer reads the
# `data/config.toml` its user creates.
{
  lib,
  config,
  pkgs,
  ...
}:
let
  # The task of the embedding queries and the reranker, as on raise.
  retrievalTask = "Given a question, retrieve passages that answer it";
  embeddingDimension = 1024;
  hivegent = "backend/.venv/bin/hivegent";
in
{
  _class = "deployStack";

  settings = {
    accept_terms = true;
    data_dir = "data";
    debug.enable = true;
    llm = {
      default = "qwen3.8-27b";
      aux = "qwen3.6-35b-a3b";
      providers.vllm = {
        base_url = "http://localhost:18080/v1";
        inference_provider = "vllm";
      };
      models = {
        "qwen3.8-27b" = {
          provider = "vllm";
          model = "qwen3.8-27b";
          reasoning = [
            "low"
            "medium"
            "high"
          ];
          vision = true;
          max_images = 16;
        };
        "qwen3.6-35b-a3b" = {
          provider = "vllm";
          model = "qwen3.6-35b-a3b";
          vision = true;
          max_images = 4;
          chat = false;
        };
      };
    };
    # pythia's embedding, reranking, and OCR models, as on raise.
    embedding = {
      provider = "openai";
      endpoint = "vllm";
      model = "qwen3-embedding-4b";
      dimension = embeddingDimension;
      query_prefix = "Instruct: ${retrievalTask}\nQuery:";
      request = {
        dimensions = embeddingDimension;
        extra_body.truncate_prompt_tokens = -1;
      };
    };
    rerank = {
      provider = "http";
      endpoint = "vllm";
      model = "qwen3-reranker-4b";
      instruction = retrievalTask;
      request.truncate_prompt_tokens = -1;
    };
    conversion.ocr.model = {
      endpoint = "vllm";
      model = "lightonocr-3-4b";
      preset = "lightonocr3_4b";
    };
    # Monty measures CPU time on Linux alone.
    sandbox.execution_clock = if pkgs.stdenv.hostPlatform.isLinux then "cpu" else "wall";
    # RAGold's dev server (`npm run dev` in the ragold repo).
    ragold.url = "http://localhost:3002";
  };

  # Web fetch may open every public page the user or a search named.
  network.web.allowHosts = [ "*" ];

  services = {
    backend = {
      process.argv = lib.mkForce [
        hivegent
        "dev"
        "--port"
        (toString config.services.backend.port)
        "--reload"
      ];
      dependsOn.db.condition = "healthy";
      # A migration may take a while, and the dev server comes up within seconds.
      healthcheck = {
        interval = 5;
        startPeriod = 600;
      };
    };
    fetch.process.argv = lib.mkForce [
      hivegent
      "fetch"
    ];
  };
}
