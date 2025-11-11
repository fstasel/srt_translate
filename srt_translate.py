#!/usr/bin/env python3
import re
import sys
import json
import logging
import argparse
import urllib.request

# ------------------------------------------------------------
# Utility functions
# ------------------------------------------------------------

def setup_logging(verbosity):
    """Set up logging level according to verbosity."""
    if verbosity == 0:
        level = logging.ERROR
    elif verbosity == 1:
        level = logging.WARNING
    elif verbosity == 2:
        level = logging.INFO
    else:
        level = logging.DEBUG
    logging.basicConfig(stream=sys.stderr, level=level,
                        format='%(asctime)s [%(levelname)s] %(message)s')


def load_input_srt(filename):
    """Load SRT content from file or stdin."""
    if filename:
        with open(filename, "r", encoding="utf-8") as f:
            return f.read()
    else:
        return sys.stdin.read()


def save_output_srt(text, filename):
    """Save SRT output to file or stdout."""
    if filename:
        with open(filename, "w", encoding="utf-8") as f:
            f.write(text)
    else:
        sys.stdout.write(text)


def extract_srt_blocks(content):
    """
    Extract SRT blocks as tuples: (index, timecode, text)
    """
    # More robust regex for multi-line text blocks
    pattern = re.compile(
        r"(\d+)\s*\n([0-9:,.\-–> ]+)\n(.*?)(?=\n\d+\s*\n|$)",
        re.DOTALL,
    )
    blocks = [(m[0], m[1].strip(), m[2].strip()) for m in pattern.findall(content)]
    logging.info(f"Extracted {len(blocks)} subtitle blocks.")
    return blocks

def post_ollama_request(base_url, model, prompt):
    """Send prompt to Ollama server."""
    data = json.dumps({"model": model, "prompt": prompt}).encode("utf-8")
    urls = [f"{base_url}/api/generate", f"{base_url}/api/completions"]

    for url in urls:
        try:
            logging.debug(f"Attempting POST {url}")
            logging.debug(f"Request: {data}")
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=300) as response:
                raw = response.read().decode("utf-8")
                logging.debug(f"Raw response: {raw}")

                # Collect partial responses
                text_accum = []
                for line in raw.strip().split("\n"):
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                        if "response" in obj and obj["response"]:
                            text_accum.append(obj["response"])
                        if obj.get("done"):
                            break
                    except Exception:
                        continue

                result = "".join(text_accum).strip()
                if not result:
                    logging.warning(f"No text extracted from Ollama response. First 300 chars:\n{raw[:300]}")
                return result

        except Exception as e:
            logging.debug(f"Request to {url} failed: {e}")
    raise RuntimeError(f"Failed to get valid response from Ollama server at {base_url}")

def detect_language(base_url, model, text):
    """Ask LLM to detect the language."""
    prompt = f"Detect the language of the following text and answer only the language name:\n\n{text}"
    lang = post_ollama_request(base_url, model, prompt).strip()
    logging.info(f"Detected input language: {lang}")
    return lang


def get_translation_directives(base_url, model, text, input_lang, output_lang):
    """Ask LLM for translation summary and special directives."""
    prompt = f"""You are a professional subtitle translator.
The subtitles are written in {input_lang}, and should be translated to {output_lang}.
Please summarize the content briefly and provide translation directives such as:
- Character names or proper nouns that should not be translated
- Cultural or contextual translation hints
- Tone or style preferences

Output JSON with two fields: "summary" and "directives". Do NOT add any other fields nor subfields.
Here is the partial text for analysis:
{text}
"""
    resp = post_ollama_request(base_url, model, prompt)

    # Clean Markdown formatting (e.g., ```json ... ```)
    cleaned = resp.strip()
    cleaned = re.sub(r"^```(?:json)?", "", cleaned, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r"```$", "", cleaned).strip()

    # Attempt to parse JSON safely
    try:
        data = json.loads(cleaned)
    except Exception as e:
        logging.warning(f"Failed to parse JSON directives: {e}")
        # Try to extract at least the summary if available
        m = re.search(r'"summary"\s*:\s*"([^"]+)"', cleaned)
        summary_guess = m.group(1) if m else ""
        data = {"summary": summary_guess, "directives": cleaned}

    summary = data.get("summary", "")
    directives = data.get("directives", "")
    logging.info(f"Subtitle summary: {summary}")
    logging.info(f"Translation directives: {directives}")

    return data


def build_translation_prompt(summary, directives, input_lang, output_lang, block_texts):
    """Build translation prompt with tagged blocks."""
    tag_intro = f"""You are translating movie subtitles from {input_lang} to {output_lang}.
Follow these guidelines:
- Keep the same meaning and natural tone.
- Preserve context and style.
- Use summary and directives for consistent translation.
Summary: {summary}
Directives: {directives}

Below are subtitle blocks to translate.
Each block starts with <BLOCK N> and ends with </BLOCK N>.
Return only the translated text blocks, preserving the same tags.
If the subtitle block contains multiple lines, consider splitting the translated text into multiple lines.
Do NOT include explanations or commentary.
"""

    tagged = []
    for i, text in enumerate(block_texts, 1):
        tagged.append(f"<BLOCK {i}>\n{text}\n</BLOCK {i}>")

    return tag_intro + "\n\n" + "\n".join(tagged)


def parse_translated_blocks(response_text, num_blocks):
    """Extract translated blocks from LLM output using tags."""
    pattern = re.compile(r"<BLOCK (\d+)>\s*(.*?)\s*</BLOCK \1>", re.DOTALL)
    translations = [""] * num_blocks
    for m in pattern.finditer(response_text):
        idx = int(m.group(1)) - 1
        if 0 <= idx < num_blocks:
            translations[idx] = m.group(2).strip()
    return translations


def translate_segments(base_url, model, summary, directives, blocks, input_lang, output_lang, seg_size=20):
    """Translate blocks in tagged segments."""
    results = []
    for i in range(0, len(blocks), seg_size):
        segment = blocks[i:i + seg_size]
        block_texts = [b[2] for b in segment]
        logging.info(f"Translating blocks {i}-{i + len(block_texts)}/{len(blocks)}: {block_texts}")
        prompt = build_translation_prompt(summary, directives, input_lang, output_lang, block_texts)
        response = post_ollama_request(base_url, model, prompt)
        translations = parse_translated_blocks(response, len(segment))
        logging.info(f"Translations: {translations}")
        if len(translations) != len(segment):
            logging.warning(f"Mismatch in block count: expected {len(segment)}, got {len(translations)}")
        for (idx, times, _), translated in zip(segment, translations):
            results.append((idx, times, translated))
    return results


def reconstruct_srt(blocks):
    """Combine translated blocks into final SRT text."""
    lines = []
    for idx, times, text in blocks:
        lines.append(f"{idx}\n{times}\n{text}\n")
    return "\n".join(lines)


# ------------------------------------------------------------
# Main
# ------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Translate subtitles using Ollama LLM")
    parser.add_argument("--input", "-i", help="Input SRT file (default: stdin)")
    parser.add_argument("--output", "-o", help="Output SRT file (default: stdout)")
    parser.add_argument("--ollama-host", required=False, default="localhost:11434", help="Ollama server host:port (default: localhost:11434)")
    parser.add_argument("--model", required=True, help="Model name on Ollama server (e.g. mistral, llama3)")
    parser.add_argument("--target-lang", required=True, help="Output language, e.g. English, Spanish, Turkish")
    parser.add_argument("--segment-size", type=int, default=20, help="Number of blocks per translation request")
    parser.add_argument("--char-limit", type=int, default=2000, help="Number of characters for context analysis")
    parser.add_argument("--verbosity", "-v", action="count", default=0, help="Increase output verbosity (-vvv for full debug)")
    args = parser.parse_args()

    setup_logging(args.verbosity)
    base_url = args.ollama_host
    if not base_url.startswith("http"):
        base_url = "http://" + base_url

    content = load_input_srt(args.input)
    blocks = extract_srt_blocks(content)
    subtext = " ".join(b[2] for b in blocks)[:args.char_limit]
    input_lang = detect_language(base_url, args.model, subtext)
    directives = get_translation_directives(base_url, args.model, subtext, input_lang, args.target_lang)
    summary = directives.get("summary", "")
    directive_text = directives.get("directives", "")
    translated_blocks = translate_segments(base_url, args.model, summary, directive_text, blocks, input_lang, args.target_lang, seg_size=args.segment_size)
    output_text = reconstruct_srt(translated_blocks)
    save_output_srt(output_text, args.output)

    logging.info("Translation completed successfully.")


if __name__ == "__main__":
    main()