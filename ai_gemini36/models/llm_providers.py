from odoo.addons.ai.utils import llm_providers


# Add Gemini 3.6 Flash to Google's supported LLM list.
for provider in llm_providers.PROVIDERS:
    if provider.name == "google":
        provider.llms.append(
            ("gemini-3.6-flash", "Gemini 3.6 Flash")
        )
        break
