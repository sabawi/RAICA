"""
Ollama Provider Implementation

Handles local Ollama model interactions for both streaming and tool calling.
"""

import asyncio
import aiohttp
import json
import logging
from typing import AsyncIterator, List, Dict, Any, Optional
from .base import LLMProvider
from . import param_map

logger = logging.getLogger(__name__)

class OllamaProvider(LLMProvider):
    """Ollama provider for local model inference"""

    PROVIDER_TYPE = "ollama"

    def _wire_params(self, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """Canonical generation parameters, resolved with explicit precedence.

        `max_tokens` is honoured here. It previously was NOT: this class read only
        `num_predict`, so every caller passing `max_tokens` (the tool lane passes
        `max_tokens=4096`) had its budget silently discarded and fell back to the 16384
        default. That the fallback happened to be LARGER is luck, not safety — the same
        drop in the other direction is what made the DeepInfra switch change behaviour.
        Precedence: an explicit Ollama-dialect `num_predict` wins, then the canonical
        `max_tokens`, then the lane's configured default.
        """
        return {
            'max_tokens': kwargs.get('num_predict',
                                     kwargs.get('max_tokens', self.get_num_predict())),
            'context_window_size': kwargs.get('context_window_size',
                                              self.get_context_window_size()),
            'think': kwargs.get('think', self.config.get('think', False)),
        }

    @staticmethod
    def _warn_if_truncated(done_reason, model, where, cap):
        """Ollama's equivalent of the OpenAI finish_reason=length guard.

        `openai.py` gained truncation detection in v1.0.0.237; this path never did, so an
        Ollama response cut off at num_predict was indistinguishable from a model that
        produced nothing. That asymmetry is actively misleading: it makes the transport
        with detection look BUGGIER than the one without, because only one of them can
        report the failure it is having.
        """
        if done_reason == 'length':
            logger.warning(
                f"✂️ TRUNCATED by num_predict: model={model} in {where} hit the "
                f"{cap}-token output cap (done_reason=length). The response is "
                f"INCOMPLETE — if the caller expects JSON it will not parse. "
                f"Raise max_tokens for this lane."
            )
            return True
        return False
    
    def __init__(self, config: Dict[str, Any]):
        """Initialize Ollama provider
        
        Args:
            config: Configuration dictionary with base_url, model, etc.
        """
        super().__init__(config)
        self.base_url = config.get('base_url', 'http://127.0.0.1:11434')
        # A configured api_key is sent as a bearer token. ollama.com (Ollama cloud) requires it; the local daemon
        # ignores the header (its config carries the placeholder "ollama"). NewX docs/DESIGN_ai_service_admin.md §3:
        # Ollama 0.40.6's local daemon does NOT use a key for cloud models, so a cloud leg points base_url at
        # https://ollama.com with api_key ${OLLAMA_API_KEY}.
        self.api_key = config.get('api_key') or ''
        self.session = None

    def _headers(self) -> Dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h
        
    async def _get_session(self) -> aiohttp.ClientSession:
        """Get or create aiohttp session"""
        if self.session is None:
            timeout = aiohttp.ClientTimeout(total=self.get_timeout())
            self.session = aiohttp.ClientSession(timeout=timeout)
        return self.session
    
    async def generate_stream(self, prompt: str, model: str, **kwargs) -> AsyncIterator[str]:
        """Generate streaming response from Ollama

        Args:
            prompt: Input prompt
            model: Model name
            **kwargs: Additional parameters (temperature, max_tokens, etc.)

        Yields:
            str: Response chunks (Ollama's separate `thinking` channel is kept out of the
            content stream and logged only — SI-124 / parity with OpenAIProvider)
        """
        session = await self._get_session()

        # Extract system prompt from kwargs if provided
        system_prompt = kwargs.get('system_prompt')

        payload = {
            "model": model,
            "prompt": prompt,
            "stream": True,
            "options": {
                "temperature": kwargs.get('temperature', self.get_temperature()),
            }
        }
        # Place think / num_ctx / num_predict via the shared translation table so
        # generate_stream honors `max_tokens` as well as `num_predict` and normalizes
        # `think` levels (bool | low | medium | high | max | xhigh->max) identically to generate_tools.
        param_map.apply_to_payload(self.PROVIDER_TYPE, payload,
                                   self._wire_params(kwargs),
                                   where='ollama.generate_stream')

        # Add system prompt to payload if provided (critical for instruction following)
        if system_prompt:
            payload["system"] = system_prompt
            logger.info(f"📋 System prompt included ({len(system_prompt)} chars)")

        think_val = payload.get('think', False)
        think_status = f"🧠 THINK ON ({think_val})" if think_val else "⚡ THINK OFF"
        system_status = f"📋 SYSTEM PROMPT: {len(system_prompt)} chars" if system_prompt else "⚠️ NO SYSTEM PROMPT"
        logger.info(f"🦙 Ollama streaming request: model={model}, prompt_len={len(prompt)}, num_ctx={payload['options']['num_ctx']}, num_predict={payload['options']['num_predict']}, {think_status}, {system_status}")

        thinking_chars = 0
        response_chars = 0
        done_reason = None

        try:
            async with session.post(
                f"{self.base_url}/api/generate",
                json=payload,
                headers=self._headers()
            ) as response:

                if response.status != 200:
                    error_text = await response.text()
                    logger.error(f"❌ Ollama API error {response.status}: {error_text}")
                    raise Exception(f"Ollama API error: {response.status} - {error_text}")

                async for line in response.content:
                    if line.strip():
                        try:
                            data = json.loads(line.decode('utf-8'))

                            # SI-124: Keep Ollama's separate `thinking` channel OUT of RAICA's
                            # content stream, downstream prompts, JSON parsers, and conversation
                            # context (parity with OpenAIProvider ignoring `reasoning_content`).
                            # Per-call local counters also eliminate the old `self._thinking_started`
                            # race across concurrent async streams.
                            if data.get('thinking'):
                                thinking_chars += len(data['thinking'])

                            if data.get('response'):
                                response_content = data['response']
                                response_chars += len(response_content)
                                yield response_content

                            if data.get('done', False):
                                done_reason = data.get('done_reason')
                                break
                        except json.JSONDecodeError:
                            logger.warning(f"⚠️ Invalid JSON from Ollama: {line}")
                            continue

                self._warn_if_truncated(
                    done_reason, model, 'generate_stream',
                    payload['options'].get('num_predict'))
                if thinking_chars > 0:
                    logger.info(
                        f"🧠 Ollama thinking hidden (excluded from stream/context): "
                        f"{thinking_chars} chars (response={response_chars} chars, done_reason={done_reason})"
                    )

        except asyncio.TimeoutError:
            logger.error("⏰ Ollama request timeout")
            raise Exception("Ollama request timed out")
        except Exception as e:
            logger.error(f"❌ Ollama streaming error: {e}")
            raise
    
    async def generate_tools(self, prompt: str, model: str, tools: List[Dict], **kwargs) -> Dict[str, Any]:
        """Generate tool calls from Ollama
        
        Args:
            prompt: Input prompt
            model: Model name
            tools: List of tool definitions
            **kwargs: Additional parameters
            
        Returns:
            Dict with tool calls and/or response text
        """
        session = await self._get_session()
        
        # Format tools for Ollama. Callers send tools ALREADY in the {"type": "function",
        # "function": {...}} shape (get_tools_definitions builds them that way), and this used
        # to wrap them a second time. Ollama cannot read a double-wrapped definition — the name
        # sits one level too deep — so the tool model saw NO schema at all and could call only
        # tools the system prompt happened to name in prose. Measured 2026-09-25: the same
        # weather tool, single-wrapped -> called; double-wrapped -> "I don't have access to a
        # real-time weather tool". Same check the OpenAI provider already makes.
        formatted_tools = []
        for tool in tools:
            if isinstance(tool, dict) and tool.get("type") == "function" and "function" in tool:
                formatted_tools.append(tool)
            else:
                formatted_tools.append({
                    "type": "function",
                    "function": tool
                })
        
        # Build messages array with system prompt if available
        messages = []
        system_prompt = kwargs.get('system_prompt')
        if system_prompt:
            # OLLAMA FIX: Modify system prompt to be more flexible with tool calling
            # Based on research: Ollama forces function calls, but we need to allow natural responses
            ollama_enhanced_prompt = system_prompt + """

CRITICAL OLLAMA TOOL CALLING INSTRUCTIONS:
- You MUST provide valid function names when calling tools
- The 'name' field cannot be empty or blank
- For document searches, use function name: "document_search"
- For web searches, use function name: "search_web"
- For published papers, use function name: "published_papers_search"

EXAMPLE CORRECT TOOL CALL:
{
  "name": "document_search",
  "arguments": {"q": "machine learning", "scope": "documents"}
}

EXAMPLE WRONG TOOL CALL (NEVER DO THIS):
{
  "name": "",
  "arguments": {"q": "machine learning", "scope": "documents"}
}

Remember: Always include a valid function name that matches available tools exactly.
"""
            messages.append({"role": "system", "content": ollama_enhanced_prompt})
            logger.info(f"🔧 OLLAMA TOOL CALLING: Added enhanced system prompt ({len(ollama_enhanced_prompt)} chars)")
        else:
            logger.warning(f"🚨 OLLAMA TOOL CALLING: NO system prompt provided - this could cause poor tool calling!")
        messages.append({"role": "user", "content": prompt})

        payload = {
            "model": model,
            "messages": messages,
            "tools": formatted_tools,
            "stream": False,
            "options": {
                "temperature": kwargs.get('temperature', 0.1),  # Lower for tool calling
            }
        }
        # think / num_ctx / num_predict are placed by the shared translation table, so
        # this transport and the OpenAI one read the SAME canonical parameters.
        param_map.apply_to_payload(self.PROVIDER_TYPE, payload,
                                   self._wire_params(kwargs),
                                   where='ollama.generate_tools')
        
        think_enabled = payload.get('think', False)
        think_status = "🧠 THINK ON" if think_enabled else "⚡ THINK OFF"
        logger.info(f"🔧 Ollama tool request: model={model}, tools={len(tools)}, num_ctx={payload['options']['num_ctx']}, num_predict={payload['options']['num_predict']}, {think_status}")
        
        try:
            async with session.post(
                f"{self.base_url}/api/chat",
                json=payload,
                headers=self._headers()
            ) as response:
                
                if response.status != 200:
                    error_text = await response.text()
                    logger.error(f"❌ Ollama tool API error {response.status}: {error_text}")
                    raise Exception(f"Ollama tool API error: {response.status} - {error_text}")
                
                response_data = await response.json()
                
                # Extract tool calls and content
                message = response_data.get('message', {})
                tool_calls = message.get('tool_calls', [])
                content = message.get('content', '')

                # DEBUG: Log the raw response to see what we're getting
                logger.info(f"🔍 OLLAMA RAW RESPONSE: {response_data}")
                logger.info(f"🔍 OLLAMA MESSAGE: {message}")
                logger.info(f"🔍 OLLAMA TOOL CALLS: {tool_calls}")

                truncated = self._warn_if_truncated(
                    response_data.get('done_reason'), model, 'generate_tools',
                    payload['options'].get('num_predict'))

                return {
                    'tool_calls': tool_calls,
                    'content': content,
                    'usage': response_data.get('usage', {}),
                    'model': model,
                    'truncated': truncated
                }
                
        except asyncio.TimeoutError:
            logger.error("⏰ Ollama tool request timeout")
            raise Exception("Ollama tool request timed out")
        except Exception as e:
            logger.error(f"❌ Ollama tool calling error: {e}")
            raise
    
    async def health_check(self) -> bool:
        """Check Ollama health
        
        Returns:
            bool: True if healthy, False otherwise
        """
        try:
            session = await self._get_session()
            async with session.get(f"{self.base_url}/api/tags", headers=self._headers()) as response:
                return response.status == 200
        except Exception as e:
            logger.error(f"❌ Ollama health check failed: {e}")
            return False
    
    async def list_models(self) -> List[str]:
        """Models this Ollama endpoint lists (/api/tags), with the configured key sent as for every other route."""
        session = await self._get_session()
        async with session.get(f"{self.base_url}/api/tags", headers=self._headers()) as response:
            if response.status != 200:
                raise RuntimeError(f"{self.base_url}/api/tags answered {response.status}: {(await response.text())[:200]}")
            data = await response.json()
        return [m.get('name') or m.get('model') for m in data.get('models', []) if m.get('name') or m.get('model')]

    def get_available_models(self) -> List[str]:
        """Get available Ollama models
        
        Returns:
            List[str]: Available model names
        """
        # This would typically make an async call to /api/tags
        # For now, return configured model as fallback
        configured_model = self.config.get('model')
        if configured_model:
            return [configured_model]
        return []
    
    def get_provider_info(self) -> Dict[str, Any]:
        """Get Ollama provider information
        
        Returns:
            Dict with provider metadata
        """
        return {
            'name': 'Ollama',
            'type': 'ollama',
            'base_url': self.base_url,
            'configured_model': self.config.get('model'),
            'supports_streaming': True,
            'supports_function_calling': True,
            'timeout': self.get_timeout(),
            'max_tokens': self.get_max_tokens(),
            'temperature': self.get_temperature()
        }
    
    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Clean up session on exit"""
        if self.session:
            await self.session.close()
            self.session = None