from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class ItemIn(BaseModel):
    """Corps accepté par POST et PUT (remplacement complet). Champs inconnus refusés."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=1000)
    quantity: int = Field(default=0, ge=0)
    price: float = Field(default=0, ge=0)


class Item(ItemIn):
    model_config = ConfigDict(extra="ignore")

    id: int
    created_at: datetime
    updated_at: datetime


class Health(BaseModel):
    status: str
    database: str
    version: str
