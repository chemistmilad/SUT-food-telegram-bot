from django.urls import path
from panel import views

urlpatterns = [
    path("", views.users_view, name="users"),
    path("users/<int:pk>/toggle-block/", views.toggle_block_view, name="toggle_block"),
    path("invites/", views.invites_view, name="invites"),
    path("invites/<int:pk>/delete/", views.delete_invite_view, name="delete_invite"),
    path("proxy/", views.proxy_view, name="proxy"),
    path("polls/", views.polls_view, name="polls"),
    path("polls/<int:pk>/", views.poll_detail_view, name="poll_detail"),
    path("notices/", views.notices_view, name="notices"),
]