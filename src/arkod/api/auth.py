import os
from typing import Annotated

import jwt
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

bearer = HTTPBearer(auto_error=False, bearerFormat="JWT")


class Unauthorized(Exception):
    pass


def get_owner_id(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> str:
    if credentials is None:
        raise Unauthorized()

    try:
        claims = jwt.decode(
            credentials.credentials,
            os.environ["ARKOD_JWT_SECRET"],
            algorithms=["HS256"],
            options={"require": ["sub", "exp"]},
        )
    except jwt.InvalidTokenError as exc:
        raise Unauthorized() from exc

    owner_id = claims["sub"]
    if not isinstance(owner_id, str) or not owner_id.strip():
        raise Unauthorized()

    return owner_id