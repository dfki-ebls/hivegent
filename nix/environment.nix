# The environment every deployment gives the backend and its model fetcher.
{
  PYTHONUNBUFFERED = "1";
  # Hugging Face downloads and transformers' weight loading draw tqdm bars,
  # whose carriage returns a log shows as raw redraws.
  HF_HUB_DISABLE_PROGRESS_BARS = "1";
  # Keeps the libraries that report usage, such as the Hugging Face hub, silent.
  HF_HUB_DISABLE_TELEMETRY = "1";
  DO_NOT_TRACK = "1";
}
