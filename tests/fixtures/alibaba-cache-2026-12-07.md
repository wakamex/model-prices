> ## Documentation Index
> Fetch the complete documentation index at: https://docs.modelstudio.console.alibabacloud.com/llms.txt
> Use this file to discover all available pages before exploring further.

# Context Cache

> When calling large models, different inference requests may contain overlapping input content (for example, multi-turn conversations or multiple questions about the same book). Context Cache technology can cache the common prefix of these requests, reducing redundant computation during inference. This improves response speed and lowers your usage costs without affecting response quality.

<meta property="og:title" content="Context Cache" />

To meet the needs of different scenarios, Context Cache offers two working modes, which you can choose from based on your requirements for convenience, determinism, and cost:

- [Explicit Cache](/en/model-studio/context-cache#825f201c5fy6o): a cache mode that requires <strong>explicit enablement</strong>. You need to proactively create a cache for the specified content to achieve deterministic hits within the validity period (5 minutes by default). In addition to Input Token billing, the Tokens used to create the cache are typically billed at 125% of the standard unit price of Input Tokens, and subsequent hits usually only cost 10% of that price. For specific prices, see [How billing works](/en/model-studio/context-cache#904e3da8aatwp). For the explicit cache usage of `qwen4-max`, see [Explicit Cache](/en/model-studio/explicit-cache-qwen4).
- [Implicit Cache](/en/model-studio/context-cache#2317ea09cfxok): this is an automatic mode that requires no additional configuration and cannot be disabled, making it suitable for general scenarios that prioritize convenience. The system <strong>automatically identifies</strong> the <strong>common prefix</strong> of request content and caches it, but the <strong>cache hit ratio is not guaranteed</strong>. For the portion that hits the cache, billing is typically at 20% of the standard unit price of Input Tokens. For specific prices, see [How billing works](/en/model-studio/context-cache#7768a4362ailr).

<table style={{ display: "table", tableLayout: "fixed", width: "100%", overflowWrap: "anywhere" }}><colgroup><col style={{ width: "20%" }} /><col style={{ width: "40%" }} /><col style={{ width: "40%" }} /></colgroup><thead><tr><th style={{ verticalAlign: "top" }}><p><strong>Item</strong></p></th><th style={{ verticalAlign: "top" }}><p><strong>Explicit Cache</strong></p></th><th style={{ verticalAlign: "top" }}><p><strong>Implicit Cache</strong></p></th></tr></thead><tbody><tr><td style={{ verticalAlign: "top" }}><p>Impact on response quality</p></td><td style={{ verticalAlign: "top" }}><p>No impact</p></td><td style={{ verticalAlign: "top" }}><p>No impact</p></td></tr><tr><td style={{ verticalAlign: "top" }}><p>Billing for Tokens used to create the cache</p></td><td style={{ verticalAlign: "top" }}><p>Typically 125% of the Input Token unit price</p></td><td style={{ verticalAlign: "top" }}><p>100% of the Input Token unit price</p></td></tr><tr><td style={{ verticalAlign: "top" }}><p>Billing for Input Tokens that hit the cache</p></td><td style={{ verticalAlign: "top" }}><p>Typically 10% of the Input Token unit price (<a href="/en/model-studio/context-cache#904e3da8aatwp">For more information, see billing details</a>)</p></td><td style={{ verticalAlign: "top" }}><p>Typically 20% of the Input Token unit price (<a href="/en/model-studio/context-cache#7768a4362ailr">For more information, see billing details</a>)</p></td></tr><tr><td style={{ verticalAlign: "top" }}><p>Minimum number of Tokens for caching</p></td><td style={{ verticalAlign: "top" }}><p>1024</p></td><td style={{ verticalAlign: "top" }}><p>1024</p></td></tr><tr><td style={{ verticalAlign: "top" }}><p>Cache validity period</p></td><td style={{ verticalAlign: "top" }}><p>5 minutes by default (reset after a hit); 1 hour optional for kimi-k3.1-pro and kimi-k3</p></td><td style={{ verticalAlign: "top" }}><p>Not fixed. The system periodically clears cache data that has been unused for a long time</p></td></tr></tbody></table>

Although the minimum Token count is the same for both modes, the meaning differs: the explicit cache is created and managed proactively by users, while the implicit cache is created and managed automatically by the system. Reaching 1,024 Tokens only means the hit condition is met and does not guarantee an actual hit.

<Note>
  Explicit cache and implicit cache are mutually exclusive; a single request can only apply one of the two modes.
</Note>

<Note>
  Provisioned throughput (PTU) deployments also support Context Cache. When a cache hit occurs, PTU quota consumption is converted based on the cache discount factor. For more information, see [Provisioned throughput long input and caching](/en/model-studio/context-cache).
</Note>

<Note>
  The following examples use the Chat Completions, DashScope, and Anthropic compatible APIs. The Responses API has a separate [Session cache](/en/model-studio/compatibility-with-openai-responses-api#example-session-cache-title) configuration.
</Note>

## Explicit Cache <span id="825f201c5fy6o" />

Compared with implicit cache, explicit cache requires explicit creation and incurs the corresponding overhead, but it achieves a higher cache hit ratio and lower access latency.

### Usage <span id="d041c165d4wi3" />

Add the `"cache_control": {"type": "ephemeral"}` marker to messages. The system traces back up to 20 `content` blocks from each `cache_control` marker position and attempts to hit the cache.

> A single request supports adding up to 4 cache markers.

- <strong>Cache miss</strong>

  The system creates a new cache block from the content between the beginning of the messages array and the `cache_control` marker, with a validity period of 5 minutes.

  > Cache creation occurs after the model responds. You are advised to attempt to hit the cache after the creation request is completed.

  > The content of a cache block must be at least 1024 tokens.
- <strong>Cache hit</strong>

  The longest matching prefix is selected as the hit cache block, and the validity period of that cache block is reset to 5 minutes.

The following example illustrates how to use it:

1. <strong>Send the first request</strong>: Send a system message containing text A of more than 1024 tokens, with a cache marker added:

```json
[{"role": "system", "content": [{"type": "text", "text": A, "cache_control": {"type": "ephemeral"}}]}]
```

The system creates the first cache block, referred to as cache block A.
2\. <strong>Send the second request:</strong> Send a request with the following structure:

```json
[
    {"role": "system", "content": A},
    <其他 message>
    {"role": "user","content": [{"type": "text", "text": B, "cache_control": {"type": "ephemeral"}}]}
]
```

- If "other messages" do not exceed 20, cache block A is hit and its validity period is reset to 5 minutes; meanwhile, the system creates a new cache block based on A, other messages, and B.
- If "other messages" exceed 20, cache block A cannot be hit, and the system still creates a new cache block based on the complete context (A + other messages + B).

### Supported models <span id="29f4500309mmr" />

<Tabs>
  <Tab title="Singapore">
    > The following models are all within the international deployment scope.

    Qwen Max: qwen4-max, qwen3.8-max, qwen3.8-max-0902, qwen3.7-max, qwen3.7-max-2026-05-20, qwen3.7-max-2026-06-08

    Qwen open-source models: qwen4-35b-a3b, qwen3.8-2.4t-a95b, qwen3.8-27b

    Qwen Plus: qwen3.7-plus, qwen3.7-plus-2026-05-26, qwen3.6-plus, qwen3.5-plus, qwen3.5-plus-2026-04-20, qwen-plus

    Qwen Flash: qwen3.8-flash, qwen3.7-flash, qwen3.7-flash-2026-07-15, qwen3.6-flash, qwen3.5-flash, qwen-flash

    Qwen Coder: qwen3-coder-flash

    Qwen VL: qwen3-vl-plus

    Macaron (MindLab deployment): mindlab/macaron-v1-tall, mindlab/macaron-v1.1-venti, mindlab/macaron-v1.1-coding-venti, mindlab/macaron-v1.1-venti-pro

    Kimi:kimi-k3.1-pro、kimi-k3
  </Tab>

  <Tab title="United States (Virginia)">
    Different service deployment scopes support different models.

    - <strong>United States deployment scope:</strong>

      Qwen Max: qwen4-max, qwen3.8-max, qwen3.7-max

      Qwen Plus: qwen3.7-plus

      Qwen Flash: qwen3.8-flash, qwen3.7-flash, qwen3.6-flash

      - Kimi: kimi-k3
    - <strong>Global service deployment scope:</strong>

      Qwen open-source models: qwen4-35b-a3b

      Qwen Max: qwen4-max, qwen3.8-max, qwen3.8-max-0902, qwen3.7-max, qwen3.7-max-2026-05-20, qwen3.7-max-2026-06-08

      Qwen Plus: qwen3.7-plus, qwen3.7-plus-2026-05-26, qwen3.6-plus, qwen3.5-plus, qwen-plus

      Qwen Flash: qwen3.8-flash, qwen3.7-flash, qwen3.7-flash-2026-07-15, qwen3.6-flash, qwen3.5-flash, qwen-flash

      Qwen Coder: qwen3-coder-flash

      Qwen VL: qwen3-vl-plus

      Kimi:kimi-k3.1-pro、kimi-k3、kimi-k2.5、kimi-k2.7-code

      GLM:glm-5.1
  </Tab>

  <Tab title="China (Beijing)">
    Qwen Max: qwen4-max, qwen3.8-max, qwen3.8-max-0902, qwen3.7-max, qwen3.7-max-2026-05-20, qwen3.7-max-2026-06-08

    Qwen open-source models: qwen4-35b-a3b, qwen3.8-2.4t-a95b, qwen3.8-27b

    Qwen Plus: qwen3.7-plus, qwen3.7-plus-2026-05-26, qwen3.6-plus, qwen3.5-plus, qwen3.5-plus-2026-04-20, qwen-plus

    Qwen Flash: qwen3.8-flash, qwen3.7-flash, qwen3.7-flash-2026-07-15, qwen3.6-flash, qwen3.5-flash, qwen-flash

    Qwen Coder: qwen3-coder-flash

    Qwen VL: qwen3-vl-plus

    Qwen Doc: qwen-doc-turbo

    Kimi:kimi-k3.1-pro、kimi-k3、kimi-k2.6、kimi-k2.5、kimi-k2.7-code

    GLM:glm-5.1
  </Tab>

  <Tab title="Germany (Frankfurt)">
    Different service deployment scopes support different models.

    - <strong>Global service deployment scope:</strong>

      Qwen open-source models: qwen4-35b-a3b

      Qwen Max: qwen4-max, qwen3.8-max, qwen3.8-max-0902, qwen3.7-max, qwen3.7-max-2026-05-20, qwen3.7-max-2026-06-08

      Qwen Plus: qwen3.7-plus, qwen3.7-plus-2026-05-26, qwen3.6-plus, qwen3.5-plus, qwen-plus

      Qwen Flash: qwen3.8-flash, qwen3.7-flash, qwen3.7-flash-2026-07-15, qwen3.6-flash, qwen3.5-flash, qwen-flash

      Qwen VL: qwen3-vl-plus

      Qwen Coder: qwen3-coder-flash

      Kimi:kimi-k3.1-pro、kimi-k3、kimi-k2.5、kimi-k2.7-code

      GLM: glm-5.1
    - <strong>EU service deployment scope:</strong>

      Qwen Plus: qwen-plus

      Qwen Flash: qwen3.8-flash, qwen3.5-flash

      Qwen VL: qwen3-vl-plus
  </Tab>

  <Tab title="Hong Kong (China)">
    Different service deployment scopes support different models.

    - <strong>Global service deployment scope:</strong>

      Qwen open-source models: qwen4-35b-a3b

      Qwen Max: qwen4-max, qwen3.8-max, qwen3.8-max-0902, qwen3.7-max, qwen3.7-max-2026-05-20, qwen3.7-max-2026-06-08

      Qwen Plus: qwen3.7-plus, qwen3.7-plus-2026-05-26, qwen3.6-plus

      Qwen Flash: qwen3.8-flash, qwen3.7-flash, qwen3.7-flash-2026-07-15, qwen3.6-flash

      Kimi: kimi-k3.1-pro, kimi-k3, kimi-k2.7-code
    - <strong>Hong Kong (China) service deployment scope:</strong>

      Qwen Plus: qwen-plus

      Qwen Flash: qwen3.8-flash, qwen3.5-flash

      Qwen VL: qwen3-vl-plus
  </Tab>

  <Tab title="Japan (Tokyo)">
    Different service deployment scopes support different models.

    - <strong>Japan service deployment scope:</strong>

      Qwen Plus: qwen3.7-plus, qwen3.7-plus-2026-05-26
    - <strong>Global service deployment scope:</strong>

      Qwen open-source models: qwen4-35b-a3b

      Qwen Max: qwen4-max, qwen3.8-max, qwen3.8-max-0902, qwen3.7-max, qwen3.7-max-2026-05-20

      Qwen Plus: qwen3.7-plus, qwen3.7-plus-2026-05-26, qwen3.6-plus

      Qwen Flash: qwen3.8-flash, qwen3.7-flash, qwen3.7-flash-2026-07-15, qwen3.6-flash

      Kimi:kimi-k3.1-pro、kimi-k3、kimi-k2.5、kimi-k2.7-code

      GLM:glm-5.1
  </Tab>
</Tabs>

### QuickStart <span id="7fc35587e9byq" />

The following examples demonstrate the cache block creation and hit mechanisms in the OpenAI-compatible, DashScope, and Anthropic-compatible protocols.

<Tabs>
  <Tab title="OpenAI-compatible">
    ```python expandable
    from openai import OpenAI
    import os

    client = OpenAI(
    # If the environment variable is not configured, replace the following line with: api_key="sk-xxx"
        api_key=os.getenv("DASHSCOPE_API_KEY"),
    # If you use a model in the Beijing region, replace base_url with: https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1
        base_url="https://{WorkspaceId}.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1",
    )

    # Simulated code repository content. The minimum cacheable prompt length is 1024 Token
    long_text_content = "<Your Code Here>" * 400

    # Function that sends the request
    def get_completion(user_input):
        messages = [
            {
                "role": "system",
                "content": [
                    {
                        "type": "text",
                        "text": long_text_content,
    # Place the cache_control mark here. This creates a cache block containing all content from the beginning of the messages array to the current content.
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            },
    # The question content differs each time
            {
                "role": "user",
                "content": user_input,
            },
        ]
        completion = client.chat.completions.create(
    # Select a model that supports Explicit Cache
            model="qwen3.8-max",
            messages=messages,
        )
        return completion

    # First request
    first_completion = get_completion("这段代码的内容是什么")
    print(f"第一次请求创建缓存 Token：{first_completion.usage.prompt_tokens_details.cache_creation_input_tokens}")
    print(f"第一次请求命中缓存 Token：{first_completion.usage.prompt_tokens_details.cached_tokens}")
    print("=" * 20)
    # Second request. The code content is identical; only the question has been changed.
    second_completion = get_completion("这段代码可以怎么优化")
    print(f"第二次请求创建缓存 Token：{second_completion.usage.prompt_tokens_details.cache_creation_input_tokens}")
    print(f"第二次请求命中缓存 Token：{second_completion.usage.prompt_tokens_details.cached_tokens}")
    ```
  </Tab>

  <Tab title="DashScope">
    <CodeGroup dropdown>
      ```python expandable
      import os
      import dashscope

      # The following is the configuration for the Singapore region. When you make the call, replace {WorkspaceId} with your actual workspace ID. The value of region varies by region.
      client = dashscope.Client(
      # If the environment variable is not configured, replace the following line with your Alibaba Cloud Model Studio API Key: api_key = "sk-xxx",
      # API Keys differ by region. To obtain an API Key, see https://www.alibabacloud.com/help/model-studio/regions
          api_key=os.getenv("DASHSCOPE_API_KEY"),
          workspace="{WorkspaceId}",
          region="ap-southeast-1",
      )

      # Simulated code repository content. The minimum cacheable prompt length is 1024 Token
      long_text_content = "<Your Code Here>" * 400

      # Function that sends the request
      def get_completion(user_input):
          messages = [
              {
                  "role": "system",
                  "content": [
                      {
                          "type": "text",
                          "text": long_text_content,
      # Place the cache_control mark here. This creates a cache block containing all content from the beginning of the messages array to the current content.
                          "cache_control": {"type": "ephemeral"},
                      }
                  ],
              },
      # The question content differs each time
              {
                  "role": "user",
                  "content": [{"text": user_input}],
              },
          ]
          response = client.multimodal.chat.create(
              model="qwen3.8-max",
              messages=messages,
          )
          return response

      # First request
      first_completion = get_completion("这段代码的内容是什么")
      print(f"第一次请求创建缓存 Token：{first_completion.usage.prompt_tokens_details['cache_creation_input_tokens']}")
      print(f"第一次请求命中缓存 Token：{first_completion.usage.prompt_tokens_details['cached_tokens']}")
      print("=" * 20)
      # Second request. The code content is identical; only the question has been changed.
      second_completion = get_completion("这段代码可以怎么优化")
      print(f"第二次请求创建缓存 Token：{second_completion.usage.prompt_tokens_details['cache_creation_input_tokens']}")
      print(f"第二次请求命中缓存 Token：{second_completion.usage.prompt_tokens_details['cached_tokens']}")
      ```

      ```java expandable
      // The minimum Java SDK version is 2.21.6
      import com.alibaba.dashscope.aigc.generation.Generation;
      import com.alibaba.dashscope.aigc.generation.GenerationParam;
      import com.alibaba.dashscope.aigc.generation.GenerationResult;
      import com.alibaba.dashscope.common.Message;
      import com.alibaba.dashscope.common.MessageContentText;
      import com.alibaba.dashscope.common.Role;
      import com.alibaba.dashscope.exception.ApiException;
      import com.alibaba.dashscope.exception.InputRequiredException;
      import com.alibaba.dashscope.exception.NoApiKeyException;

      import java.util.Arrays;
      import java.util.Collections;

      public class Main {
          private static final String MODEL = "qwen3-coder-flash";
      // Simulate code repository content (400 repetitions to ensure it exceeds 1024 Token)
          private static final String LONG_TEXT_CONTENT = generateLongText(400);
          private static String generateLongText(int repeatCount) {
              StringBuilder sb = new StringBuilder();
              for (int i = 0; i < repeatCount; i++) {
                  sb.append("<Your Code Here>");
              }
              return sb.toString();
          }
          private static GenerationResult getCompletion(String userQuestion)
                  throws NoApiKeyException, ApiException, InputRequiredException {
      // The following is the URL for the Singapore region. When you make the call, replace WorkspaceId with your actual workspace ID. The URL varies by region.
              Generation gen = new Generation("http", "https://{WorkspaceId}.ap-southeast-1.maas.aliyuncs.com/api/v1");

      // Build the system message with cache control
              MessageContentText systemContent = MessageContentText.builder()
                      .type("text")
                      .text(LONG_TEXT_CONTENT)
                      .cacheControl(MessageContentText.CacheControl.builder()
                              .type("ephemeral") // 设置缓存类型
                              .build())
                      .build();

              Message systemMsg = Message.builder()
                      .role(Role.SYSTEM.getValue())
                      .contents(Collections.singletonList(systemContent))
                      .build();
              Message userMsg = Message.builder()
                      .role(Role.USER.getValue())
                      .content(userQuestion)
                      .build();

      // Build the request parameters
              GenerationParam param = GenerationParam.builder()
                      .model(MODEL)
                      .messages(Arrays.asList(systemMsg, userMsg))
                      .resultFormat(GenerationParam.ResultFormat.MESSAGE)
                      .build();
              return gen.call(param);
          }

          private static void printCacheInfo(GenerationResult result, String requestLabel) {
              System.out.printf("%s创建缓存 Token: %d%n", requestLabel, result.getUsage().getPromptTokensDetails().getCacheCreationInputTokens());
              System.out.printf("%s命中缓存 Token: %d%n", requestLabel, result.getUsage().getPromptTokensDetails().getCachedTokens());
          }

          public static void main(String[] args) {
              try {
      // First request
                  GenerationResult firstResult = getCompletion("这段代码的内容是什么");
                  printCacheInfo(firstResult, "第一次请求");
                  System.out.println(new String(new char[20]).replace('\0', '='));            // 第二次请求
                  GenerationResult secondResult = getCompletion("这段代码可以怎么优化");
                  printCacheInfo(secondResult, "第二次请求");
              } catch (NoApiKeyException | ApiException | InputRequiredException e) {
                  System.err.println("API调用失败: " + e.getMessage());
                  e.printStackTrace();
              }
          }
      }
      ```
    </CodeGroup>
  </Tab>

  <Tab title="Anthropic-compatible">
    ```python expandable
    import anthropic
    import os

    api_key = os.getenv("DASHSCOPE_API_KEY")
    client = anthropic.Anthropic(
    # If the environment variable is not configured, replace the following line with: api_key="sk-xxx"
        api_key=api_key,
    # If you use a model in the Beijing region, replace base_url with: https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/apps/anthropic
        base_url="https://{WorkspaceId}.ap-southeast-1.maas.aliyuncs.com/apps/anthropic",
        default_headers={"Authorization": f"Bearer {api_key}"},
    )

    # Simulated code repository content. The minimum cacheable prompt length is 1024 Token
    long_text_content = "<Your Code Here>" * 400

    # Function that sends the request
    def get_completion(user_input):
        response = client.messages.create(
    # Select a model that supports Explicit Cache
            model="qwen3.8-max",
            max_tokens=1024,
            system=[
                {
                    "type": "text",
                    "text": long_text_content,
    # Place the cache_control mark here to create the system text content as a cache block. You can also place it in a message in the messages array.
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=[
    # The question content differs each time
                {"role": "user", "content": user_input},
            ],
        )
        return response

    # First request
    first_completion = get_completion("这段代码的内容是什么")
    print(f"第一次请求创建缓存 Token：{first_completion.usage.cache_creation_input_tokens}")
    print(f"第一次请求命中缓存 Token：{first_completion.usage.cache_read_input_tokens}")
    print("=" * 20)
    # Second request. The code content is identical; only the question has been changed.
    second_completion = get_completion("这段代码可以怎么优化")
    print(f"第二次请求创建缓存 Token：{second_completion.usage.cache_creation_input_tokens}")
    print(f"第二次请求命中缓存 Token：{second_completion.usage.cache_read_input_tokens}")
    ```
  </Tab>
</Tabs>

The simulated code repository content enables Explicit Cache by adding the `cache_control` mark. Subsequent question requests targeting this code repository can reuse the cache block without recalculation, delivering faster responses and lower costs than before the cache was created.

```plaintext
第一次请求创建缓存 Token：1605
第一次请求命中缓存 Token：0
====================
第二次请求创建缓存 Token：0
第二次请求命中缓存 Token：1605
```

### Fine-grained control with multiple cache marks <span id="2bb8a2e7desl2" />

In complex scenarios, prompts typically consist of multiple parts with different reuse frequencies. Using multiple cache marks enables fine-grained control.

For example, the prompt of an intelligent customer service bot typically includes:

- <strong>System persona:</strong> Highly stable, almost never changes.
- <strong>External knowledge:</strong> Semi-stable, obtained through knowledge base retrieval or tool queries, and may remain unchanged across consecutive conversations.
- <strong>Conversation history:</strong> Grows dynamically.
- <strong>Current question:</strong> Different each time.

If the entire prompt is cached as a whole, any minor change (such as a change in external knowledge) may cause a cache miss.

You can set up to four cache marks in a request to create separate cache blocks for different parts of the prompt, improving the hit ratio and enabling fine-grained control.

### Set the cache validity period (TTL) <span id="explicit-cache-ttl" />

The default validity period of Explicit Cache is 5 minutes, reset on each hit. kimi-k3.1-pro and kimi-k3 support setting the validity period to 5 minutes (`5m`) or 1 hour (`1h`), with `5m` as the default. Add the `ttl` field to the `cache_control` mark to set it:

```json
{
  "type": "text",
  "text": "<指定的提示词>",
  "cache_control": {"type": "ephemeral", "ttl": "1h"}
}
```

If `ttl` is not set, the default is `5m`. When a cache is hit within its validity period, it is renewed based on the TTL of the current request. For the billing ratios of different TTL values for kimi-k3.1-pro and kimi-k3, see the exception notes in [How billing works](/en/model-studio/context-cache#904e3da8aatwp).

### How billing works <span id="904e3da8aatwp" />

Explicit Cache only affects how input tokens are billed. The rules are as follows:

- <strong>Cache creation</strong>: Newly created cache content is billed at 125% of the standard input unit price. If the cache content of a new request contains an existing cache as a prefix, only the newly added portion is billed (that is, the number of new cache tokens minus the number of existing cache tokens).

  For example: if cache A of 1200 tokens already exists and a new request needs to cache content AB of 1500 tokens, the first 1200 tokens are billed as a cache hit (10% of the standard unit price), and the newly added 300 tokens are billed as cache creation (125% of the standard unit price).

  > The number of tokens used for cache creation can be viewed through the `cache_creation_input_tokens` parameter.
- <strong>Cache hit</strong>: Billed at 10% of the standard input unit price.

  > The number of cache hit tokens can be viewed through the `cached_tokens` parameter.
- <strong>Other tokens</strong>: Tokens that neither hit nor create a cache are billed at the original price.
- <strong>Exceptions</strong>: The Explicit Cache unit prices of the following models do not follow the general ratios above. For specific prices, see the Bailian console.

  - qwen4-max, qwen4-35b-a3b: The Explicit Cache creation and hit prices do not follow the general ratios above. For specific prices, see the Bailian console.
  - qwen3.8-max, qwen3.8-max-0902, qwen3.8-2.4t-a95b: Cache creation is billed at 125% of the standard input unit price, but the cache hit price is not 10% of the standard input unit price.
  - qwen3.8-flash: <strong>The cache creation price is not 125% of the standard input unit price</strong>, and the cache hit price is not 10% of the standard input unit price either; the ratios also vary by region.
  - kimi-k3.1-pro, kimi-k3: The cache validity period can be 5 minutes or 1 hour. Cache hits are billed at 10% of the standard input unit price; cache creation is billed at 100% of the standard input unit price for 5 minutes and 200% for 1 hour.
  - Macaron (MindLab deployment): Cache creation and cache hits for mindlab/macaron-v1-tall, mindlab/macaron-v1.1-venti, mindlab/macaron-v1.1-coding-venti, and mindlab/macaron-v1.1-venti-pro are all billed at fixed unit prices that do not follow the general ratios above. For specific prices, see the model information pages ([mindlab/macaron-v1-tall](/en/model-studio/macaron-v1-tall-by-mindlab), [mindlab/macaron-v1.1-venti](/en/model-studio/macaron-v1-1-venti-by-mindlab), [mindlab/macaron-v1.1-coding-venti](/en/model-studio/macaron-v1-1-coding-venti-by-mindlab), [mindlab/macaron-v1.1-venti-pro](/en/model-studio/macaron-v1-1-venti-pro-by-mindlab)) or the Bailian console.

### Cacheable content <span id="6b2bbf688a3dl" />

Only the following message types in the `messages` array support adding cache marks:

- System Message

  <Note>
    If the request contains the `tools` parameter (Function Calling scenarios), tool definitions participate in cache calculation as part of the system message. Tool definitions do not support independent caching; cache marks added to tool definitions are ignored, and cache marks can only be added to the content of messages.
  </Note>
- User Message

  > When creating a cache with the `qwen3-vl-plus` model, the `cache_control` mark can be placed after multimodal content or text, and its position does not affect caching the entire user message.
- Assistant Message
- Tool Message (that is, the result after a tool is executed)

Taking a system message as an example, you need to change the `content` field to an array and add the `cache_control` field:

```json
{
  "role": "system",
  "content": [
    {
      "type": "text",
      "text": "<指定的提示词>",
      "cache_control": {
        "type": "ephemeral"
      }
    }
  ]
}
```

This structure also applies to other message types in the `messages` array.

### Cache limits <span id="3ac7cbab7fzz0" />

- The minimum cacheable prompt length is <strong>1024</strong> tokens.
- The cache uses a backward prefix matching strategy, and the system automatically checks the most recent 20 content blocks. If the content to be matched is more than 20 content blocks away from the message with the `cache_control` mark, the cache cannot be hit.
- Only setting `type` to `ephemeral` is supported. The default cache validity period is 5 minutes; kimi-k3.1-pro and kimi-k3 can set it to 5 minutes (`5m`) or 1 hour (`1h`) through the `ttl` field. For more information, see [Set the cache validity period (TTL)](/en/model-studio/context-cache#explicit-cache-ttl).
- A single request supports at most 4 cache marks.

  > If the number of cache marks is greater than 4, only the last four cache marks take effect.

### Improving the Function Calling cache hit ratio <span id="a7c4e9f21bn6q" />

Because tool definitions are serialized into JSON strings for cache calculation, ensure that the tool definitions are exactly the same in every request to avoid cache invalidation. Specifically, note the following:

- <strong>Consistent tool list order</strong>: The order of tools in the tools array must remain consistent;
- <strong>Consistent field order</strong>: The order of JSON fields of the same tool must remain consistent;
- <strong>Consistent field structure</strong>: Do not omit or add fields, even if a field is empty or optional.

### Optimizing message structure in parallel tool call scenarios <span id="h3-parallel-tool-opt" />

In parallel tool call scenarios, the model returns multiple `tool_calls` at once, and you need to execute these tools one by one and return the results. If each tool result is passed in as a separate `tool` message, multiple consecutive messages of the same role each occupy a `content` block position in the message array. When the number of `content` blocks between the content to be matched (such as the cache mark on a system message) and the last `tool` message exceeds 20, the cache will not be hit.

<strong>Optimization</strong>: Before sending a request, merge consecutive `tool` messages of the same role into one message + multiple `content` blocks in advance, reducing the block levels in the message array and lowering the risk of exceeding the 20-block lookback window.

<strong>Before merging (separate messages, not recommended)</strong>

Each tool result is a separate `tool` message, and multiple messages each occupy an independent `content` block position:

```python
# After parallel tool calls, return the results one by one (not recommended)
# If there are many tools, consecutive tool messages may push the cache mark beyond the 20-block lookback range
messages.extend([
    {
        "role": "tool",
        "tool_call_id": "call_abc123",
        "content": "北京当前气温：25°C，晴"
    },
    {
        "role": "tool",
        "tool_call_id": "call_def456",
        "content": "当前时间：2024-01-15 14:30:00"
    },
    {
        "role": "tool",
        "tool_call_id": "call_ghi789",
        "content": "1 USD = 7.24 CNY"
    }
])
```

<strong>After merging (merged messages, recommended)</strong>

Merge all tool results into one message + multiple `content` blocks, and add the `cache_control` mark to the last `content` block:

```python
# After parallel tool calls, merge the results before returning them (recommended)
# Collect all tool results as the content blocks of a single message to reduce the total number of messages
tool_results = []
for tool_call in response.choices[0].message.tool_calls:
# Execute each tool and obtain the returned results
    result = execute_tool(tool_call.function.name, tool_call.function.arguments)
    tool_results.append({
        "type": "text",
        "text": result,
        "tool_call_id": tool_call.id
    })

# Add the cache_control mark to the last content block (a stable position)
if tool_results:
    tool_results[-1]["cache_control"] = {"type": "ephemeral"}

# Merge into a single message and append it to the messages array
messages.append({
    "role": "tool",
    "content": tool_results
})
```

Additional `cache_control` marks can be set at other stable positions in the message array (such as the end of the system message). A single request supports at most 4 marks, and distributing them properly can further improve the cache hit ratio.

### Usage examples <span id="e6a07a16d4o9z" />

<Accordion title="Different questions about a long text">
  ```python expandable
  from openai import OpenAI
  import os

  client = OpenAI(
      api_key=os.getenv("DASHSCOPE_API_KEY"),
  # The following is the URL for the Singapore region. When you make the call, replace WorkspaceId with your actual workspace ID. The URL varies by region.
      base_url="https://{WorkspaceId}.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1",
  )

  # Simulated code repository content
  long_text_content = "<Your Code Here>" * 400

  # Function that sends the request
  def get_completion(user_input):
      messages = [
          {
              "role": "system",
              "content": [
                  {
                      "type": "text",
                      "text": long_text_content,
  # Place the cache_control mark here, which creates a cache from the beginning of the prompt to the end of this content (i.e., the simulated code repository content).
                      "cache_control": {"type": "ephemeral"},
                  }
              ],
          },
          {
              "role": "user",
              "content": user_input,
          },
      ]
      completion = client.chat.completions.create(
  # Select a model that supports Explicit Cache
          model="qwen3.8-max",
          messages=messages,
      )
      return completion

  # First request
  first_completion = get_completion("这段代码的内容是什么")
  created_cache_tokens = first_completion.usage.prompt_tokens_details.cache_creation_input_tokens
  print(f"第一次请求创建缓存 Token：{created_cache_tokens}")
  hit_cached_tokens = first_completion.usage.prompt_tokens_details.cached_tokens
  print(f"第一次请求命中缓存 Token：{hit_cached_tokens}")
  print(f"第一次请求未命中也未创建缓存的 Token：{first_completion.usage.prompt_tokens-created_cache_tokens-hit_cached_tokens}")
  print("=" * 20)
  # Second request. The code content is identical; only the question has been changed.
  second_completion = get_completion("这段代码有哪些可以优化的地方")
  created_cache_tokens = second_completion.usage.prompt_tokens_details.cache_creation_input_tokens
  print(f"第二次请求创建缓存 Token：{created_cache_tokens}")
  hit_cached_tokens = second_completion.usage.prompt_tokens_details.cached_tokens
  print(f"第二次请求命中缓存 Token：{hit_cached_tokens}")
  print(f"第二次请求未命中也未创建缓存的 Token：{second_completion.usage.prompt_tokens-created_cache_tokens-hit_cached_tokens}")
  ```

  This example caches the content of a code repository as a prefix, and then asks different questions about the repository.

  ```plaintext
  第一次请求创建缓存 Token：1605
  第一次请求命中缓存 Token：0
  第一次请求未命中也未创建缓存的 Token：13
  ====================
  第二次请求创建缓存 Token：0
  第二次请求命中缓存 Token：1605
  第二次请求未命中也未创建缓存的 Token：15
  ```

  > To ensure model performance, the system appends a small number of internal tokens, which are billed at the standard input price. For more information, see [FAQ](/en/model-studio/context-cache#b728b718d5dxf).
</Accordion>

<Accordion title="Cache the tool list during Function Calling">
  When caching system messages in Function Calling scenarios, the `tools` parameter is cached as part of the system message. You must ensure that the tool definitions are exactly the same in every request (including tool order, field order, and field structure), and add the `cache_control` mark to the last content in messages.

  The following is the complete process: the first request creates the cache, and the second request hits the cache.

  ```python expandable
  from openai import OpenAI
  import os

  client = OpenAI(
      api_key=os.getenv("DASHSCOPE_API_KEY"),
      base_url="https://{WorkspaceId}.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1",
  )

  # Simulated code repository content, ensuring it exceeds the minimum 1024 Token threshold of Explicit Cache
  long_text_content = "<Your Code Here>" * 400

  # Tool definitions: ensure they are completely identical in every request (tool order, field order, field structure)
  tools = [
      {
          "type": "function",
          "function": {
              "name": "get_weather",
  "description": "Query the current weather information for a specified city",
              "parameters": {
                  "type": "object",
                  "properties": {
                      "city": {
                          "type": "string",
  "description": "City name, such as Beijing, Shanghai, New York, etc."
                      },
                      "unit": {
                          "type": "string",
  "description": "Temperature unit, celsius (Celsius) or fahrenheit (Fahrenheit), defaults to celsius",
                          "enum": ["celsius", "fahrenheit"]
                      }
                  },
                  "required": ["city"],
                  "additionalProperties": False
              },
              "strict": True
          }
      },
      {
          "type": "function",
          "function": {
              "name": "get_current_time",
  "description": "Query the current date and time for a specified time zone",
              "parameters": {
                  "type": "object",
                  "properties": {
                      "timezone": {
                          "type": "string",
  "description": "IANA time zone name, such as Asia/Shanghai, America/New_York, etc., defaults to Asia/Shanghai"
                      }
                  },
                  "required": [],
                  "additionalProperties": False
              },
              "strict": True
          }
      },
      {
          "type": "function",
          "function": {
              "name": "convert_currency",
  "description": "Convert currency amounts based on real-time exchange rates",
              "parameters": {
                  "type": "object",
                  "properties": {
                      "from_currency": {
                          "type": "string",
  "description": "ISO 4217 code of the source currency, such as CNY, USD, EUR, etc."
                      },
                      "to_currency": {
                          "type": "string",
  "description": "ISO 4217 code of the target currency"
                      },
                      "amount": {
                          "type": "number",
  "description": "Amount to convert"
                      }
                  },
                  "required": ["from_currency", "to_currency", "amount"],
                  "additionalProperties": False
              },
              "strict": True
          }
      }
  ]

  def get_completion(user_input, messages=None):
      if messages is None:
          messages = [
              {
                  "role": "system",
                  "content": [
                      {
                          "type": "text",
                          "text": long_text_content,
  # Place the cache_control mark here, which creates a cache block from the beginning of the messages array to the current content location.
  # cache_control can only be added to the content of messages, not to tools
                          "cache_control": {"type": "ephemeral"},
                      }
                  ],
              }
          ]

      messages.append({"role": "user", "content": user_input})

      completion = client.chat.completions.create(
  # Select a model that supports Explicit Cache
          model="qwen3.7-plus",
          messages=messages,
          tools=tools,
  # Disable deep thinking mode
          extra_body={"enable_thinking": False},
      )
      return completion

  # First request: create the cache
  print("=== 第一次请求（创建缓存）===")
  first_completion = get_completion("北京现在天气怎么样？")
  usage = first_completion.usage
  print(f"Prompt Tokens: {usage.prompt_tokens}")
  print(f"创建缓存 Token: {usage.prompt_tokens_details.cache_creation_input_tokens}")
  print(f"命中缓存 Token: {usage.prompt_tokens_details.cached_tokens}")
  print(f"模型选择了工具: {[t.function.name for t in first_completion.choices[0].message.tool_calls or []]}")
  print()

  # Second request: the same system message, only the question content is changed, and the cache is hit
  print("=== 第二次请求（命中缓存）===")
  messages = [
      {
          "role": "system",
          "content": [
              {
                  "type": "text",
                  "text": long_text_content,
                  "cache_control": {"type": "ephemeral"},
              }
          ],
      }
  ]
  second_completion = get_completion("上海现在天气怎么样？", messages=messages)
  usage = second_completion.usage
  print(f"Prompt Tokens: {usage.prompt_tokens}")
  print(f"创建缓存 Token: {usage.prompt_tokens_details.cache_creation_input_tokens}")
  print(f"命中缓存 Token: {usage.prompt_tokens_details.cached_tokens}")
  print(f"模型选择了工具: {[t.function.name for t in second_completion.choices[0].message.tool_calls or []]}")
  ```

  Run the code to get output similar to the following:

  ```plaintext
  === 第一次请求（创建缓存）===
   Prompt Tokens: 2174
   创建缓存 Token: 2156
   命中缓存 Token: 0
   模型选择了工具: ['get_weather']

   === 第二次请求（命中缓存）===
   Prompt Tokens: 2174
   创建缓存 Token: 0
   命中缓存 Token: 2156
   模型选择了工具: ['get_weather']
  ```
</Accordion>

<Accordion title="Continuous multi-turn conversation">
  In daily chat multi-turn conversation scenarios, you can add the cache mark to the last content in the messages array of each request. Starting from the second turn, each request hits and refreshes the cache block created in the previous turn, and also creates a new cache block.

  ```python expandable
  from openai import OpenAI
  import os

  client = OpenAI(
      api_key=os.getenv("DASHSCOPE_API_KEY"),
  # The following is the URL for the Singapore region. When you make the call, replace WorkspaceId with your actual workspace ID. The URL varies by region.
      base_url="https://{WorkspaceId}.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1",
  )

  system_prompt = "你是说话风趣的人。" * 400
  messages = [{"role": "system", "content": system_prompt}]

  def get_completion(messages):
      completion = client.chat.completions.create(
          model="qwen3.8-max",
          messages=messages,
      )
      return completion

  while True:
      user_input = input("请输入：")
      messages.append({"role": "user", "content": [{"type": "text", "text": user_input, "cache_control": {"type": "ephemeral"}}]})
      completion = get_completion(messages)
      print(f"[AI Response] {completion.choices[0].message.content}")
      messages.append(completion.choices[0].message)
      created_cache_tokens = completion.usage.prompt_tokens_details.cache_creation_input_tokens
      hit_cached_tokens = completion.usage.prompt_tokens_details.cached_tokens
      uncached_tokens = completion.usage.prompt_tokens - created_cache_tokens - hit_cached_tokens
      print(f"[Cache Info] 创建缓存 Token：{created_cache_tokens}")
      print(f"[Cache Info] 命中缓存 Token：{hit_cached_tokens}")
      print(f"[Cache Info] 未命中也未创建缓存的 Token：{uncached_tokens}")
  ```

  Run the code above and enter questions to communicate with the large model. Each question hits the cache block created in the previous turn.
</Accordion>

## Implicit Cache <span id="2317ea09cfxok" />

### Supported models <span id="3a87ca9564291" />

<Tabs>
  <Tab title="Singapore">
    > The following models are all within the international deployment scope.

    - <strong>Full-modal models</strong>

      - Qwen Omni: `qwen3.8-omni-flash`
    - <strong>Text generation models</strong>

      - Qwen Max: qwen4-max, qwen3.8-max, qwen3.8-max-0902, qwen3.7-max, qwen3.7-max-2026-05-20, qwen3.7-max-2026-06-08, qwen-max
      - Qwen Plus: qwen3.7-plus, qwen3.7-plus-2026-05-26, qwen-plus
      - Qwen Flash: qwen3.8-flash, qwen3.7-flash, qwen3.7-flash-2026-07-15, qwen-flash
      - Qwen Coder: qwen3-coder-flash
      - Qwen Character: qwen-plus-character, qwen-flash-character, qwen-plus-character-ja
      - Qwen open-source: qwen4-35b-a3b, qwen3.8-2.4t-a95b, qwen3.8-27b
      - DeepSeek: deepseek-v4.1-flash, deepseek-v4.1-flash-1017, deepseek-v4-pro, deepseek-v4-pro-0813, deepseek-v4-flash-0731
      - GLM (deployed on Alibaba Cloud Model Studio): glm-5.3, glm-5.3-prime, glm-5.2, glm-5.2-fast-preview, glm-5.1
      - Kimi (deployed on Alibaba Cloud Model Studio): kimi-k3.1-pro, kimi-k3, kimi-k2.7-code
      - Kimi (deployed by Moonshot AI): kimi/kimi-k3
      - GLM (deployed by Zhipu): ZHIPU/GLM-5.3, ZHIPU/GLM-5.2
      - Macaron (deployed by MindLab): mindlab/macaron-v1-tall, mindlab/macaron-v1.1-venti, mindlab/macaron-v1.1-coding-venti, mindlab/macaron-v1.1-venti-pro
    - <strong>Visual understanding models</strong>

      - Qwen VL: qwen3-vl-plus
  </Tab>

  <Tab title="China (Beijing)">
    - <strong>Full-modal models</strong>

      - Qwen Omni: `qwen3.8-omni-flash`
    - <strong>Text generation models</strong>

      - Qwen Max: qwen4-max, qwen3.8-max, qwen3.8-max-0902, qwen3.7-max, qwen3.7-max-2026-05-20, qwen3.7-max-2026-06-08, qwen-max
      - Qwen Plus: qwen3.7-plus, qwen3.7-plus-2026-05-26, qwen-plus
      - Qwen Flash: qwen3.8-flash, qwen3.7-flash, qwen3.7-flash-2026-07-15, qwen-flash
      - Qwen Coder: qwen3-coder-flash
      - Qwen Character: qwen-plus-character, qwen-flash-character
      - Qwen open-source: qwen4-35b-a3b, qwen3.8-2.4t-a95b, qwen3.8-27b
      - DeepSeek: deepseek-v4.1-flash, deepseek-v4.1-flash-1017, deepseek-v4-pro, deepseek-v4-pro-0813, deepseek-v4-flash-0731
      - Kimi: kimi-k3.1-pro, kimi-k3, kimi-k2.7-code, kimi-k2.6, kimi-k2.5
      - GLM: glm-5.3, glm-5.3-prime, glm-5.2, glm-5.2-fast-preview, glm-5.1, glm-5
      - MiniMax: MiniMax-M2.5
    - <strong>Visual understanding models</strong>

      - Qwen VL: qwen3-vl-plus
  </Tab>

  <Tab title="United States (Virginia)">
    Different service deployment scopes support different models.

    - <strong>Global service deployment scope:</strong>

      - Full-modal models

        - Qwen Omni: `qwen3.8-omni-flash`

      - Text generation models

        - Qwen Max: qwen4-max, qwen3.8-max, qwen3.8-max-0902, qwen3.7-max, qwen3.7-max-2026-05-20, qwen3.7-max-2026-06-08
        - Qwen Plus: qwen3.7-plus, qwen3.7-plus-2026-05-26, qwen-plus
        - Qwen Flash: qwen3.8-flash, qwen3.7-flash, qwen3.7-flash-2026-07-15, qwen-flash
        - Qwen Coder: qwen3-coder-flash
        - Qwen open-source: qwen4-35b-a3b
        - Qwen Character: qwen-plus-character, qwen-flash-character
        - DeepSeek: deepseek-v4.1-flash, deepseek-v4.1-flash-1017, deepseek-v4-pro, deepseek-v4-pro-0813, deepseek-v4-flash-0731
        - Kimi (deployed on Alibaba Cloud Model Studio): kimi-k3.1-pro, kimi-k3, kimi-k2.7-code, kimi-k2.5
        - GLM (deployed on Alibaba Cloud Model Studio): glm-5.3, glm-5.2, glm-5.1

      - Visual understanding models

        - Qwen VL: qwen3-vl-plus
    - <strong>United States service deployment scope:</strong>

      - Text generation models

        - Qwen Max: qwen4-max, qwen3.8-max, qwen3.7-max
        - Qwen Plus: qwen3.7-plus
        - Qwen Flash: qwen3.8-flash, qwen3.7-flash
        - DeepSeek: deepseek-v4-pro, deepseek-v4-pro-0813, deepseek-v4-flash-0731
        - GLM (deployed on Alibaba Cloud Model Studio): glm-5.2
  </Tab>

  <Tab title="Germany (Frankfurt)">
    Different service deployment scopes support different models.

    - <strong>Global service deployment scope:</strong>

      - Full-modal models

        - Qwen Omni: `qwen3.8-omni-flash`

      - Text generation models

        - Qwen Max: qwen4-max, qwen3.8-max, qwen3.8-max-0902, qwen3.7-max, qwen3.7-max-2026-05-20, qwen3.7-max-2026-06-08
        - Qwen Plus: qwen3.7-plus, qwen3.7-plus-2026-05-26, qwen-plus
        - Qwen Flash: qwen3.8-flash, qwen3.7-flash, qwen3.7-flash-2026-07-15, qwen-flash
        - Qwen Coder: qwen3-coder-flash
        - Qwen open-source: qwen4-35b-a3b
        - Qwen Character: qwen-plus-character
        - DeepSeek: deepseek-v4.1-flash, deepseek-v4-pro, deepseek-v4.1-flash-1017, deepseek-v4-pro-0813, deepseek-v4-flash-0731
        - Kimi (deployed on Alibaba Cloud Model Studio): kimi-k3.1-pro, kimi-k3, kimi-k2.7-code, kimi-k2.5
        - GLM (deployed on Alibaba Cloud Model Studio): glm-5.3, glm-5.2, glm-5.1

      - Visual understanding models

        - Qwen VL: qwen3-vl-plus
    - <strong>European Union service deployment scope:</strong>

      - Text generation models

        - Qwen Plus: qwen-plus
        - Qwen Flash: qwen3.8-flash
      - Visual understanding models

        - Qwen VL: qwen3-vl-plus
  </Tab>

  <Tab title="Hong Kong (China)">
    Different service deployment scopes support different models.

    - <strong>Global service deployment scope:</strong>

      - Qwen Omni: `qwen3.8-omni-flash`

      - Qwen Max: qwen4-max, qwen3.8-max, qwen3.8-max-0902, qwen3.7-max, qwen3.7-max-2026-05-20, qwen3.7-max-2026-06-08

      - Qwen Plus: qwen3.7-plus, qwen3.7-plus-2026-05-26

      - Qwen Flash: qwen3.8-flash, qwen3.7-flash, qwen3.7-flash-2026-07-15

      - Qwen open-source: qwen4-35b-a3b

      - Qwen Character: qwen-plus-character

      - DeepSeek (deployed on Alibaba Cloud Model Studio): deepseek-v4.1-flash-1017, deepseek-v4.1-flash, deepseek-v4-pro-0813, deepseek-v4-flash-0731

      - GLM (deployed on Alibaba Cloud Model Studio): glm-5.3, glm-5.2

      - KIMI (deployed on Alibaba Cloud Model Studio): kimi-k3.1-pro, kimi-k3, kimi-k2.7-code
    - <strong>Hong Kong (China) service deployment scope:</strong>

      - Text generation models

        - Qwen Plus: qwen-plus
        - Qwen Flash: qwen3.8-flash
      - Visual understanding models

        - Qwen VL: qwen3-vl-plus
  </Tab>

  <Tab title="Japan (Tokyo)">
    Different service deployment scopes support different models.

    - <strong>Japan service deployment scope:</strong>

      - Text generation models

        - Qwen Plus: qwen3.7-plus, qwen3.7-plus-2026-05-26
        - DeepSeek (deployed on Alibaba Cloud Model Studio): deepseek-v4-pro
    - <strong>Global service deployment scope:</strong>

      - Full-modal models

        - Qwen Omni: `qwen3.8-omni-flash`

      - Text generation models

        - Qwen Max: qwen4-max, qwen3.8-max, qwen3.8-max-0902, qwen3.7-max, qwen3.7-max-2026-05-20
        - Qwen Plus: qwen3.7-plus, qwen3.7-plus-2026-05-26
        - Qwen Flash: qwen3.8-flash, qwen3.7-flash, qwen3.7-flash-2026-07-15
        - Qwen open-source: qwen4-35b-a3b
        - Qwen Character: qwen-plus-character
        - DeepSeek (deployed on Alibaba Cloud Model Studio): deepseek-v4.1-flash, deepseek-v4.1-flash-1017, deepseek-v4-pro, deepseek-v4-pro-0813, deepseek-v4-flash-0731
        - GLM (deployed on Alibaba Cloud Model Studio): glm-5.3, glm-5.2, glm-5.1
        - Kimi (deployed on Alibaba Cloud Model Studio): kimi-k3.1-pro, kimi-k3, kimi-k2.5, kimi-k2.7-code
  </Tab>
</Tabs>

### How it works <span id="cf508f91cc3x4" />

When you send a request to a model that supports implicit caching, this feature is automatically enabled. The system works as follows:

1. <strong>Lookup</strong>: After receiving a request, the system checks, based on the <strong>prefix matching</strong> principle, whether the cache contains a common prefix of the content in the `messages` array of the request.
2. <strong>Determination</strong>:

   - If the cache is hit, the system directly uses the cached result to perform inference on the subsequent parts.
   - If the cache is not hit, the system processes the request as usual and stores the prefix of the current prompt in the cache for use by subsequent requests.

> The system periodically clears cache data that has not been used for a long time. The context cache hit probability is not 100%. Even if the request contexts are identical, the cache may still not be hit. The actual hit probability is determined by the system.

<Note>
  For models deployed on Alibaba Cloud Bailian that support implicit caching, when there is a common prefix of at least 1024 tokens between requests, that common prefix meets the technical conditions for implicit cache writes and hits. For GLM models deployed by Zhipu, the threshold is 512.
</Note>

Reaching the minimum number of tokens does not guarantee a cache hit. Whether the cache is actually hit also depends on factors such as cache generation status, cache validity period, and system scheduling. Refer to the number of cache-hit tokens in the API response as the source of truth.

### Improve the cache hit probability <span id="879d1c813epsv" />

The hit logic of implicit caching determines whether the <strong>prefixes</strong> of different requests share duplicated content. To increase the hit probability, <strong>place the duplicated content at the beginning of the prompt and the differing content at the end.</strong>

- <strong>Text models</strong>: Suppose the system has cached "ABCD"; the request "ABE" may hit the "AB" part, while the request "BCD" cannot hit.
- <strong>Visual understanding models:</strong>

  - Asking multiple questions about the <strong>same image or video</strong>: placing the image or video before the text information increases the hit probability.
  - Asking the same question about <strong>different images or videos</strong>: placing the text information before the image or video increases the hit probability.

### Billing <span id="7768a4362ailr" />

Enabling implicit cache mode incurs no additional fees.

When a request hits the cache, the cache-hit input tokens are billed as `cached_token`, with discount ratios varying by model; input tokens that are not hit are billed at the standard `input_token` price. Output tokens are still billed at the original price.

- Models other than deepseek-v4.1-flash, deepseek-v4.1-flash-1017, deepseek-v4-pro, deepseek-v4-pro-0813, deepseek-v4-flash-0731, qwen4-max, qwen4-35b-a3b, qwen3.8-max, qwen3.8-max-0902, qwen3.8-flash, qwen3.8-2.4t-a95b, qwen3.8-omni-flash, mindlab/macaron-v1-tall, mindlab/macaron-v1.1-venti, mindlab/macaron-v1.1-coding-venti, mindlab/macaron-v1.1-venti-pro: the unit price of `cached_token` is <strong>20%</strong> of the unit price of `input_token`
- qwen3.8-omni-flash: cache-hit input tokens are billed at a fixed unit price; for the unit price in each region, see [Model Price](/en/model-studio/model-pricing#ea2cc071fdn3e).
- deepseek-v4-pro: the unit price of `cached_token` is not 20% of the unit price of `input_token`; for the specific prices, see the Bailian console
- deepseek-v4.1-flash, deepseek-v4.1-flash-1017: `cached_token` is billed at a fixed unit price, which is \$0.003 (off-peak) and \$0.006 (peak) per million tokens in all regions.
- deepseek-v4-pro-0813, deepseek-v4-flash-0731: the unit price of `cached_token` is <strong>10%</strong> of the unit price of `input_token`
- qwen4-max, qwen4-35b-a3b, qwen3.8-max, qwen3.8-max-0902, qwen3.8-flash, qwen3.8-2.4t-a95b: the unit price of `cached_token` is not 20% of the unit price of `input_token`; for the specific prices, see the Bailian console
- GLM (deployed on Alibaba Cloud Bailian): the `cached_token` unit price ratio varies by region; for the specific prices, see the Bailian console. glm-5.3, glm-5.3-prime, glm-5.2, and glm-5.2-fast-preview are <strong>20%</strong> when deployed in the scope of US services in Singapore and the United States (Virginia), and <strong>25%</strong> in other regions; glm-5.1 is <strong>18.57%</strong> in Singapore and <strong>20%</strong> in other regions; glm-5 is <strong>20%</strong>
- Macaron (deployed by MindLab): the unit price of `cached_token` is not 20% of the unit price of `input_token`; for the specific prices, see the model information pages ([mindlab/macaron-v1-tall](/en/model-studio/macaron-v1-tall-by-mindlab), [mindlab/macaron-v1.1-venti](/en/model-studio/macaron-v1-1-venti-by-mindlab), [mindlab/macaron-v1.1-coding-venti](/en/model-studio/macaron-v1-1-coding-venti-by-mindlab), [mindlab/macaron-v1.1-venti-pro](/en/model-studio/macaron-v1-1-venti-pro-by-mindlab)) or the Bailian console

Example: A request contains 10,000 input tokens, of which 5,000 hit the cache. The fee is calculated as follows:

- Cache-miss tokens (5,000): billed at 100% of the unit price
- Cache-hit tokens (5,000): billed at 20% of the unit price

The total input fee is 60% of that in the no-cache mode: (50% × 100%) + (50% × 20%) = 60%.

<Image src="https://help-static-aliyun-doc.aliyuncs.com/assets/img/en-US/1913916571/p893561.png" alt="image.png" width={350} />

You can obtain the number of cache-hit tokens from the `cached_tokens` property in the [Response](/en/model-studio/context-cache#366ab5759d8ab).

> Calls via [OpenAI-compatible-Batch (file input)](/en/model-studio/batch-interfaces-compatible-with-openai) cannot enjoy the cache discount.

### Cache hit examples <span id="366ab5759d8ab" />

<Tabs>
  <Tab title="Text generation models">
    <Tabs>
      <Tab title="OpenAI-compatible">
        After you call a model in an OpenAI-compatible manner and the implicit cache is triggered, you can get a response like the following. You can view the number of cache-hit tokens in `usage.prompt_tokens_details.cached_tokens` (this value is part of `usage.prompt_tokens`).

        ```json expandable
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "我是阿里云开发的一款超大规模语言模型，我叫千问。"
                    },
                    "finish_reason": "stop",
                    "index": 0,
                    "logprobs": null
                }
            ],
            "object": "chat.completion",
            "usage": {
                "prompt_tokens": 3019,
                "completion_tokens": 104,
                "total_tokens": 3123,
                "prompt_tokens_details": {
                    "cached_tokens": 2048
                }
            },
            "created": 1735120033,
            "system_fingerprint": null,
            "model": "qwen-plus",
            "id": "chatcmpl-6ada9ed2-7f33-9de2-8bb0-78bd4035025a"
        }
        ```
      </Tab>

      <Tab title="DashScope">
        After you call a model by using the DashScope Python SDK or HTTP and the implicit cache is triggered, you can get a response like the following. You can view the number of cache-hit tokens in `usage.prompt_tokens_details.cached_tokens` (this value is part of `usage.input_tokens`.)

        ```json expandable
        {
            "status_code": 200,
            "request_id": "f3acaa33-e248-97bb-96d5-cbeed34699e1",
            "code": "",
            "message": "",
            "output": {
                "text": null,
                "finish_reason": null,
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": "我是一个来自阿里云的大规模语言模型，我叫千问。我可以生成各种类型的文本，如文章、故事、诗歌、故事等，并能够根据不同的场景和需求进行变换和扩展。此外，我还能够回答各种问题，提供帮助和解决方案。如果您有任何问题或需要帮助，请随时告诉我，我会尽力提供支持。请注意，连续重复相同的内容可能无法获得更详细的答复，建议您提供更多具体信息或变化提问方式以便我更好地理解您的需求。"
                        }
                    }
                ]
            },
            "usage": {
                "input_tokens": 3019,
                "output_tokens": 101,
                "prompt_tokens_details": {
                    "cached_tokens": 2048
                },
                "total_tokens": 3120
            }
        }
        ```
      </Tab>

      <Tab title="Anthropic-compatible">
        After you call a model in an Anthropic-compatible manner and the implicit cache is triggered, you can view the number of cache-hit tokens in `usage.cache_read_input_tokens` (this value is not counted in `usage.input_tokens` but reported separately).

        ```json
        {
            "id": "msg_01XFDUDYJgAACzvnptvVoYEL",
            "type": "message",
            "role": "assistant",
            "content": [
                {
                    "type": "text",
                    "text": "这段内容是重复的占位文本"
                }
            ],
            "model": "qwen3.7-max",
            "stop_reason": "end_turn",
            "usage": {
                "input_tokens": 82,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 1536,
                "output_tokens": 14
            }
        }
        ```
      </Tab>
    </Tabs>
  </Tab>

  <Tab title="Visual understanding models">
    <Tabs>
      <Tab title="OpenAI-compatible">
        After you call a model in an OpenAI-compatible manner and the implicit cache is triggered, you can get a response like the following. You can view the number of cache-hit tokens in `usage.prompt_tokens_details.cached_tokens` (this token count is part of `usage.prompt_tokens`).

        ```json expandable
        {
          "id": "chatcmpl-3f3bf7d0-b168-9637-a245-dd0f946c700f",
          "choices": [
            {
              "finish_reason": "stop",
              "index": 0,
              "logprobs": null,
              "message": {
                "content": "这张图像展示了一位女性和一只狗在海滩上互动的温馨场景。女性穿着格子衬衫，坐在沙滩上，面带微笑地与狗进行互动。狗是一只大型的浅色犬种，戴着彩色的项圈，前爪抬起，似乎在与女性握手或击掌。背景是广阔的海洋和天空，阳光从画面的右侧照射过来，给整个场景增添了一种温暖而宁静的氛围。",
                "refusal": null,
                "role": "assistant",
                "audio": null,
                "function_call": null,
                "tool_calls": null
              }
            }
          ],
          "created": 1744956927,
          "model": "qwen3-vl-plus",
          "object": "chat.completion",
          "service_tier": null,
          "system_fingerprint": null,
          "usage": {
            "completion_tokens": 93,
            "prompt_tokens": 1316,
            "total_tokens": 1409,
            "completion_tokens_details": null,
            "prompt_tokens_details": {
              "audio_tokens": null,
              "cached_tokens": 1152
            }
          }
        }
        ```
      </Tab>

      <Tab title="DashScope">
        After you call a model by using the DashScope Python SDK or HTTP and the implicit cache is triggered, the number of cache-hit tokens is included in the total input tokens (usage.input\_tokens); where to view it varies by region and model:

        - Beijing region:

          - `qwen3-vl-plus`: view it in `usage.prompt_tokens_details.cached_tokens`
        - Singapore region: view `usage.cached_tokens` for all models

        > Models currently using `usage.cached_tokens` will be upgraded to `usage.prompt_tokens_details.cached_tokens` in the future.

        ```json expandable
        {
          "status_code": 200,
          "request_id": "06a8f3bb-d871-9db4-857d-2c6eeac819bc",
          "code": "",
          "message": "",
          "output": {
            "text": null,
            "finish_reason": null,
            "choices": [
              {
                "finish_reason": "stop",
                "message": {
                  "role": "assistant",
                  "content": [
                    {
                      "text": "这张图像展示了一位女性和一只狗在海滩上互动的温馨场景。女性穿着格子衬衫，坐在沙滩上，面带微笑地与狗进行互动。狗是一只大型犬，戴着彩色项圈，前爪抬起，似乎在与女性握手或击掌。背景是广阔的海洋和天空，阳光从画面右侧照射过来，给整个场景增添了一种温暖而宁静的氛围。"
                    }
                  ]
                }
              }
            ]
          },
          "usage": {
            "input_tokens": 1292,
            "output_tokens": 87,
            "input_tokens_details": {
              "text_tokens": 43,
              "image_tokens": 1249
            },
            "total_tokens": 1379,
            "output_tokens_details": {
              "text_tokens": 87
            },
            "image_tokens": 1249,
            "cached_tokens": 1152
          }
        }
        ```
      </Tab>

      <Tab title="Anthropic-compatible">
        When you call a vision understanding model using the Anthropic-compatible method and implicit cache is triggered, the number of tokens served from cache is reflected in the `usage.cache_read_input_tokens` field (consistent with text generation models).

        ```json
        {
          "id": "msg_01XFDUDYJgAACzvnptvVoYEL",
          "type": "message",
          "role": "assistant",
          "content": [
            {
              "type": "text",
              "text": "这张图片展示了一位女性和一只狗在海滩上互动的温馨场景。"
            }
          ],
          "model": "qwen3-vl-plus",
          "stop_reason": "end_turn",
          "usage": {
            "input_tokens": 369,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 896,
            "output_tokens": 28
          }
        }
        ```
      </Tab>
    </Tabs>
  </Tab>
</Tabs>

### Typical scenarios <span id="c54101d34fvj1" />

If your different requests share the same prefix information, context cache can effectively improve the inference speed of these requests, and reduce inference costs and time-to-first-token latency. The following are several typical application scenarios:

1. <strong>Question answering based on long text</strong>

   Applicable to business scenarios where multiple requests are sent against a fixed long text (such as novels, textbooks, and legal documents).

   <strong>Message array of the first request</strong>

```python
messages = [{"role": "system","content": "你是一个语文老师，你可以帮助学生进行阅读理解。"},
          {"role": "user","content": "<文章内容> 这篇课文表达了作者怎样的思想感情？"}]
```

<strong>Message array of subsequent requests</strong>

```python
messages = [{"role": "system","content": "你是一个语文老师，你可以帮助学生进行阅读理解。"},
          {"role": "user","content": "<文章内容> 请赏析这篇课文的第三自然段。"}]
```

Although the questions differ, they are all based on the same article. The identical system prompt and article content constitute a large amount of repeated prefix information, with a high probability of cache hits.
2\. <strong>Code completion</strong>

In code completion scenarios, the large language model performs code completion based on the code present in the context. As the user continues coding, the prefix part of the code remains unchanged. Context cache can cache the previous code to speed up completion.
3\. <strong>Multi-turn conversation</strong>

To implement multi-turn conversations, the conversation information of each round must be added to the messages array, so each round's request shares the same prefix as the previous rounds, resulting in a high probability of cache hits.

<strong>Message array of the first round</strong>

```python
messages=[{"role": "system","content": "You are a helpful assistant."},
          {"role": "user","content": "你是谁？"}]
```

<strong>Message array of the second round</strong>

```python
messages=[{"role": "system","content": "You are a helpful assistant."},
          {"role": "user","content": "你是谁？"},
          {"role": "assistant","content": "我是由阿里云开发的千问。"},
          {"role": "user","content": "你能干什么？"}]
```

As the number of conversation rounds increases, the inference speed and cost advantages brought by the cache become more pronounced.
4\. <strong>Role-playing or Few Shot</strong>

In role-playing or few-shot learning scenarios, you usually need to include a large amount of information in the prompt to guide the output format of the large language model, so different requests share a large amount of repeated prefix information.

Taking a large language model playing a marketing expert as an example, the system prompt contains a large amount of text information. The following is an example of messages from two requests:

```python
system_prompt = """你是一位经验丰富的营销专家。请针对不同产品提供详细的营销建议，格式如下：

1. 目标受众：xxx

2. 主要卖点：xxx

3. 营销渠道：xxx
...
12. 长期发展策略：xxx

请确保你的建议具体、可操作，并与产品特性高度相关。"""

# The user message of the first request asks about a smartwatch
messages_1=[
  {"role": "system", "content": system_prompt},
  {"role": "user", "content": "请为一款新上市的智能手表提供营销建议。"}
]

# The user message of the second request asks about a laptop; since the system_prompt is the same, there is a high probability of a Cache hit
messages_2=[
  {"role": "system", "content": system_prompt},
  {"role": "user", "content": "请为一款新上市的笔记本电脑提供营销建议。"}
]
```

With context cache, even if the user frequently changes the product type being asked about (for example, from smartwatches to laptops), the system can respond quickly after the cache is triggered.
5\. <strong>Video Understanding</strong>

In video understanding scenarios, if you ask multiple questions about the same video, placing `video` before `text` increases the probability of cache hits; if you ask the same question about different videos, placing `text` before `video` increases the probability of cache hits. The following is an example of messages from two requests about the same video:

````python
# The user message of the first request asks about the content of this video
messages1 = [
    {"role":"system","content":[{"text": "You are a helpful assistant."}]},
    {"role": "user",
        "content": [
            {"video": "https://help-static-aliyun-doc.aliyuncs.com/file-manage-files/zh-CN/20250328/eepdcq/phase_change_480p.mov"},
            {"text": "这段视频的内容是什么?"}
        ]
    }
]

# The user message of the second request asks questions about video timestamps; since both questions are based on the same video, placing video before text gives a high probability of a Cache hit
messages2 = [
    {"role":"system","content":[{"text": "You are a helpful assistant."}]},
    {"role": "user",
        "content": [
            {"video": "https://help-static-aliyun-doc.aliyuncs.com/file-manage-files/zh-CN/20250328/eepdcq/phase_change_480p.mov"},
            {"text": "请你描述下视频中的一系列活动事件，以JSON格式输出开始时间（start_time）、结束时间（end_time）、事件（event），不要输出```json```代码段"}
        ]
    }
]
````

## FAQ <span id="b7552d704f6zp" />

### Q: What is the validity period of context cache (how long can it be retained)? <span id="faq-ttl-h3" />

A: The validity period of context cache depends on the cache type:

- <strong>Explicit Cache</strong>: The default validity period is 5 minutes, and it is reset to 5 minutes after each hit; if not hit within 5 minutes, the system automatically clears the cache block. For kimi-k3.1-pro and kimi-k3, the validity period can be set to 1 hour. For more information, see [Set cache validity period (TTL)](/en/model-studio/context-cache#explicit-cache-ttl).
- <strong>Implicit cache</strong>: Automatically managed by the system with no fixed validity period; the system periodically clears cache data that has not been used for a long time.

<Note>
  The validity period here refers to the lifecycle of context cache during API calls, which is not the same feature as the conversation history displayed in the <strong>Debugging</strong> panel of the <strong>Experience Center</strong>.
</Note>

### Q: How do I disable implicit cache? <span id="c2021da48cz8w" />

A: It cannot be disabled. Implicit cache is enabled for all applicable model requests on the premise that it does not affect response quality, and it reduces usage costs and improves response speed when the cache is hit.

### Q: Why is there no cache hit after I create an explicit cache? <span id="4192bc246bbsb" />

A: Possible reasons are as follows:

- The cache is not hit within 5 minutes after creation, and the system clears the cache block after the validity period expires;
- When the interval between the last `content` and the existing cache block is greater than 20 `content` blocks, the cache is not hit. We recommend that you create a new cache block.

### Q: Is the validity period reset after an explicit cache hit? <span id="659b1eb4b88x0" />

A: Yes. Each hit resets the validity period of the cache block to 5 minutes.

### Q: Is Explicit Cache shared across different accounts? <span id="39c3701cb21ax" />

A: No. Whether implicit cache or explicit cache, data is isolated at the account level and is not shared.

### Q: Is Explicit Cache shared across different models used by the same account? <span id="bf7bad26d5mry" />

A: No. Cache data is isolated across models and is not shared.

### Q: Why does `input_tokens` in `usage` not equal the sum of `cache_creation_input_tokens` and `cached_tokens`? <span id="b728b718d5dxf" />

A: To ensure model output quality, the backend service appends a small number of tokens (usually within 10) after the prompt provided by the user. These tokens come after the `cache_control` mark, so they are not counted toward cache creation or reads, but they are included in the total `input_tokens`.

### Q: How do I view the number of cache hit tokens over a period of time (by day/week)? <span id="faq-cache-stats-by-day-h3" />

A: You can obtain cache hit data for a specified period in the following ways:

- <strong>Monitoring:</strong> On the "[Monitoring](https://modelstudio.console.alibabacloud.com/cn-beijing/model/telemetry)" page in the Model Studio console, select the target model and time range, and view the `cache_tokens` metric (statistics available at minute/hour granularity).
- <strong>Billing details:</strong> Export billing details from the "Bill Details" page in the Model Studio console, filter records related to "cache hit" (`cache`) by billing type, and group and aggregate them by date to obtain daily cache hit token metering data. For detailed operations, see [Bill query and cost management](/en/model-studio/bill-query-and-cost-management).
