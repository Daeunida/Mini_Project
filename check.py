# import os
# from dotenv import load_dotenv
# from openai import OpenAI

# load_dotenv(override=True)

# client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
# model = os.getenv("OPENAI_MODEL")

# print("사용 모델:", model)

# try:
#     response = client.responses.create(
#         model=model,
#         input="Say OK."
#     )

#     print("API 호출 성공")
#     print(response.output_text)

# except Exception as e:
#     print("오류 유형:", type(e).__name__)
#     print("HTTP 상태 코드:", getattr(e, "status_code", None))
#     print("오류 코드:", getattr(e, "code", None))
#     print("오류 상세:", e)

import os
from dotenv import load_dotenv

load_dotenv(override=True)

key = os.getenv("OPENAI_API_KEY")

print("API Key:", key[:10] + "..." + key[-4:])