from openai import OpenAI

client = OpenAI()

# 批量分类用便宜的小模型
CLASSIFY_MODEL = "gpt-5-mini"

def classify(text):
    return client.chat.completions.create(model=CLASSIFY_MODEL, messages=[{"role": "user", "content": text}])

def hard_question(q):
    # o3 推理更强，难题才用
    return client.responses.create(model="o3", input=q)
