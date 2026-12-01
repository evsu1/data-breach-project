"""GPU inference using the same backends as the Vermont workflows."""

from dataclasses import dataclass

from .storage import SETTINGS


class ContextLimit(ValueError):
    pass


@dataclass
class Generation:
    text: str
    finish_reason: str


def chat_template(tokenizer, messages, **kwargs):
    try:
        return tokenizer.apply_chat_template(messages, enable_thinking=False, **kwargs)
    except TypeError:
        return tokenizer.apply_chat_template(messages, **kwargs)


def check_context(prompt_tokens, output_tokens):
    if prompt_tokens + output_tokens + 128 > SETTINGS["context_tokens"]:
        raise ContextLimit(f"Prompt has {prompt_tokens} tokens and reserves {output_tokens} for output")


class QwenEngine:
    def __init__(self, model_id, ocr):
        from vllm import LLM, SamplingParams

        options = {"limit_mm_per_prompt": {"image": 1}} if ocr else {}
        self.llm = LLM(
            model=model_id, dtype=SETTINGS["dtype"], max_model_len=SETTINGS["context_tokens"],
            gpu_memory_utilization=SETTINGS["qwen_gpu_memory"], **options,
        )
        self.tokenizer = self.llm.get_tokenizer()
        self.sampling = SamplingParams

    def prepare(self, messages, output_tokens, image=None):
        if image is not None:
            messages = [dict(message) for message in messages]
            messages[-1]["content"] = (
                "<|vision_start|><|image_pad|><|vision_end|>\n" + messages[-1]["content"]
            )
        prompt = chat_template(self.tokenizer, messages, tokenize=False, add_generation_prompt=True)
        count = len(self.tokenizer(prompt, add_special_tokens=False)["input_ids"])
        check_context(count, output_tokens)
        return {"prompt": prompt, "multi_modal_data": {"image": [image]}} if image is not None else prompt

    def generate(self, requests, output_tokens):
        parameters = self.sampling(temperature=SETTINGS["temperature"], max_tokens=output_tokens)
        outputs = self.llm.generate(requests, parameters, use_tqdm=False)
        return [Generation(item.outputs[0].text, item.outputs[0].finish_reason or "") for item in outputs]


class GemmaEngine:
    def __init__(self, model_id):
        import torch
        from transformers import AutoModelForMultimodalLM, AutoProcessor

        self.torch = torch
        self.processor = AutoProcessor.from_pretrained(model_id)
        self.model = AutoModelForMultimodalLM.from_pretrained(
            model_id, dtype=torch.bfloat16, device_map="auto",
        )
        self.model.eval()

    def prepare(self, messages, output_tokens, image=None):
        if image is not None:
            messages = [dict(message) for message in messages]
            messages[-1]["content"] = [
                {"type": "image", "image": image}, {"type": "text", "text": messages[-1]["content"]},
            ]
        inputs = chat_template(
            self.processor, messages, tokenize=True, return_dict=True,
            return_tensors="pt", add_generation_prompt=True,
        )
        check_context(inputs["input_ids"].shape[-1], output_tokens)
        return inputs

    def generate(self, requests, output_tokens):
        results = []
        for request in requests:
            inputs = request.to(self.model.device)
            input_length = inputs["input_ids"].shape[-1]
            with self.torch.inference_mode():
                output = self.model.generate(**inputs, max_new_tokens=output_tokens, do_sample=False)
            generated = output[0][input_length:]
            finish = "length" if len(generated) >= output_tokens else "stop"
            results.append(Generation(self.processor.decode(generated, skip_special_tokens=True), finish))
        return results


def load_engine(model, stage):
    model_id = SETTINGS["models"][model][stage]
    print(f"Loading {model_id} for {stage}", flush=True)
    return QwenEngine(model_id, stage == "ocr") if model == "qwen" else GemmaEngine(model_id)


def render_page(pdf, page_index):
    import fitz
    from PIL import Image

    scale = SETTINGS["render_dpi"] / 72
    pixmap = pdf.load_page(page_index).get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
    image = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
    limit = SETTINGS["max_image_side"]
    image.thumbnail((limit, limit), Image.Resampling.LANCZOS)
    return image
