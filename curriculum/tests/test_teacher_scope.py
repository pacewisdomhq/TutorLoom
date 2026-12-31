# SPDX-FileCopyrightText: 2026 Pace Wisdom Solutions Pvt. Ltd.
# SPDX-License-Identifier: Apache-2.0

"""A teacher only reaches the courses, learners and answers they are assigned to."""

from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APIClient

from curriculum.models import Course, Module, Node, Quiz, QuizOption, QuizQuestion, Task, TaskSubmission
from curriculum.permissions import can_manage_course
from organizations.models import Batch, BatchStudent, Organization, OrganizationMember
from rbac.models import Role

pytestmark = pytest.mark.django_db
User = get_user_model()


@pytest.fixture
def s():
    """One organisation; teacher N teaches course N through batch N, where student N learns."""
    org = Organization.objects.create(name="Scope Org", slug="scope-org")
    roles = {name: Role.objects.get_or_create(name=name)[0] for name in ("org_admin", "teacher", "student")}
    today = timezone.localdate()
    ns = SimpleNamespace(org=org, users={}, members={}, courses={}, batches={}, nodes={}, quizzes={}, options={})

    def member(name, role):
        user = User.objects.create_user(email=f"{name}@scope.test", first_name=name)
        ns.users[name] = user
        ns.members[name] = OrganizationMember.objects.create(organization=org, user=user, role=roles[role])
        return ns.members[name]

    member("admin", "org_admin")
    ns.users["superuser"] = User.objects.create_superuser(email="root@scope.test", password="password123")
    for n in (1, 2):
        course = Course.objects.create(organization=org, title=f"Course {n}", status="Published")
        batch = Batch.objects.create(
            organization=org, name=f"Batch {n}",
            start_date=today - timedelta(days=1), end_date=today + timedelta(days=30),
        )
        batch.courses.add(course)
        teacher = member(f"teacher{n}", "teacher")
        teacher.batches.add(batch)
        course.teachers.add(teacher)
        student = member(f"student{n}", "student")
        BatchStudent.objects.create(batch=batch, student=student)

        node = Node.objects.create(module=Module.objects.create(course=course, title="M"), title="Node")
        task = Task.objects.create(node=node, title="Lab")
        TaskSubmission.objects.create(task=task, student=student, payload={"text": f"essay {n}"})
        quiz = Quiz.objects.create(node=node, name="Quiz")
        question = QuizQuestion.objects.create(quiz=quiz, question_text="Q")
        right = QuizOption.objects.create(question=question, option_text="Right", is_correct=True)
        wrong = QuizOption.objects.create(question=question, option_text="Wrong")
        ns.courses[n], ns.batches[n], ns.nodes[n], ns.quizzes[n] = course, batch, node, quiz
        ns.options[n] = (question, right, wrong)
    return ns


def _client(s, who):
    client = APIClient()
    client.force_authenticate(user=s.users[who])
    return client


def _course_url(s, n):
    return f"/api/organizations/{s.org.pk}/courses/{s.courses[n].pk}/"


def _roadmap_url(s, n):
    return f"{_course_url(s, n)}roadmap/"


def _node_url(s, n):
    return f"{_course_url(s, n)}modules/{s.nodes[n].module_id}/nodes/{s.nodes[n].pk}/"


def _batch_url(s, n):
    return f"/api/organizations/{s.org.pk}/batches/{s.batches[n].pk}/"


def _pks(s, *numbers):
    return [s.courses[n].pk for n in numbers]


# ── Adding courses to a batch ─────────────────────────────────────────────────

@pytest.mark.parametrize("method", ["patch", "put"])
def test_teacher_cannot_add_an_unassigned_course_to_a_batch(s, method):
    client = _client(s, "teacher1")
    batch = s.batches[1]
    body = {"courses": _pks(s, 1, 2)}
    if method == "put":
        body.update(name=batch.name, start_date=str(batch.start_date), end_date=str(batch.end_date))

    res = getattr(client, method)(_batch_url(s, 1), body, format="json")

    assert res.status_code == 400
    assert "courses" in res.data
    assert list(batch.courses.all()) == [s.courses[1]]
    assert client.patch(_course_url(s, 2), {"title": "x"}, format="json").status_code == 403


def test_teacher_cannot_create_a_batch_with_an_unassigned_course(s):
    today = timezone.localdate()
    body = {"name": "New", "start_date": str(today), "end_date": str(today), "courses": _pks(s, 2)}
    url = f"/api/organizations/{s.org.pk}/batches/"

    assert _client(s, "teacher1").post(url, body, format="json").status_code == 400
    assert not Batch.objects.filter(name="New").exists()
    body["courses"] = _pks(s, 1)
    assert _client(s, "teacher1").post(url, body, format="json").status_code == 201


def test_teacher_cannot_add_an_archived_course(s):
    archived = Course.objects.create(organization=s.org, title="Old", status="Archived")
    archived.teachers.add(s.users["teacher1"])
    res = _client(s, "teacher1").patch(_batch_url(s, 1), {"courses": _pks(s, 1) + [archived.pk]}, format="json")
    assert res.status_code == 400


def test_teacher_can_keep_remove_and_add_own_courses(s):
    client = _client(s, "teacher1")
    own = Course.objects.create(organization=s.org, title="Own", status="Published")
    own.teachers.add(s.users["teacher1"])
    # Batch 2 holds a course teacher 1 is not assigned to; saving it unchanged still works.
    for n, courses in ((1, _pks(s, 1)), (1, _pks(s, 1) + [own.pk]), (1, _pks(s, 1)), (2, _pks(s, 2))):
        assert client.patch(_batch_url(s, n), {"courses": courses}, format="json").status_code == 200
        assert set(s.batches[n].courses.values_list("pk", flat=True)) == set(courses)


@pytest.mark.parametrize("who", ["admin", "superuser"])
def test_admin_can_add_any_course_to_a_batch(s, who):
    res = _client(s, who).patch(_batch_url(s, 1), {"courses": _pks(s, 1, 2)}, format="json")
    assert res.status_code == 200
    assert s.batches[1].courses.count() == 2


# ── Routes that take a teacher id ─────────────────────────────────────────────

def _teacher_data_urls(s, teacher_id):
    base = f"/api/organizations/{s.org.pk}"
    return [
        f"{base}/learner-progress/?teacher_id={teacher_id}",
        f"{base}/learner-progress/export/?teacher_id={teacher_id}",
        f"{base}/teacher-dashboard/{teacher_id}/",
    ]


@pytest.mark.parametrize("target", ["teacher2", "admin", "student1"])
def test_teacher_cannot_use_another_users_id(s, target):
    client = _client(s, "teacher1")
    for url in _teacher_data_urls(s, s.users[target].pk):
        assert client.get(url).status_code == 403, url


def test_teacher_gets_403_for_a_malformed_teacher_id(s):
    for url in _teacher_data_urls(s, "not-a-uuid")[:2]:
        assert _client(s, "teacher1").get(url).status_code == 403, url


@pytest.mark.parametrize("who", ["teacher1", "admin", "superuser"])
def test_own_id_and_admins_still_work(s, who):
    client = _client(s, who)
    progress, export, dashboard = _teacher_data_urls(s, s.users["teacher1"].pk)
    res = client.get(progress)
    assert res.status_code == 200
    assert b"student1@scope.test" in res.content
    assert b"student2@scope.test" not in res.content
    assert client.get(export).status_code == 200
    assert client.get(dashboard).status_code == 200


# ── Quiz answers on the roadmap ───────────────────────────────────────────────

def test_roadmap_hides_answers_until_the_quiz_is_passed(s):
    client = _client(s, "student1")
    question, right, wrong = s.options[1]
    submit = f"/api/quizzes/{s.quizzes[1].pk}/submit/"

    def roadmap():
        res = client.get(_roadmap_url(s, 1))
        assert res.status_code == 200
        assert b"option_text" in res.content
        return res.content

    for answers in ([], [{"question": question.pk, "selected_option": wrong.pk}]):
        assert client.post(submit, {"answers": answers}, format="json").data["passed"] is False
        assert b"is_correct" not in roadmap()

    answers = [{"question": question.pk, "selected_option": right.pk}]
    assert client.post(submit, {"answers": answers}, format="json").data["passed"] is True
    assert b"is_correct" in roadmap()


# ── Course content of unassigned courses ──────────────────────────────────────

def test_unassigned_teacher_cannot_read_course_content(s):
    client = _client(s, "teacher1")
    assert client.get(_node_url(s, 2)).status_code == 403
    assert client.get(_roadmap_url(s, 2)).status_code == 403
    assert client.post(f"/api/nodes/{s.nodes[2].pk}/complete/").status_code == 403
    assert client.get(f"/api/nodes/{s.nodes[2].pk}/task/result/").status_code == 403


@pytest.mark.parametrize("who", ["teacher2", "admin", "superuser"])
def test_assigned_teacher_and_admins_see_content_with_answers(s, who):
    for url in (_node_url(s, 2), _roadmap_url(s, 2)):
        res = _client(s, who).get(url)
        assert res.status_code == 200
        assert b"is_correct" in res.content


def test_teacher_enrolled_as_learner_gets_no_answers(s):
    BatchStudent.objects.create(batch=s.batches[2], student=s.members["teacher1"])
    for url in (_node_url(s, 2), _roadmap_url(s, 2)):
        res = _client(s, "teacher1").get(url)
        assert res.status_code == 200
        assert b"option_text" in res.content
        assert b"is_correct" not in res.content


def test_archived_course_content_is_admin_only(s):
    s.courses[1].status = "Archived"
    s.courses[1].save()
    for url in (_node_url(s, 1), _roadmap_url(s, 1)):
        assert _client(s, "teacher1").get(url).status_code == 403
        assert _client(s, "admin").get(url).status_code == 200


def test_roadmap_works_out_the_course_permission_once(s, monkeypatch):
    for i in range(3):
        node = Node.objects.create(module=s.nodes[1].module, title=f"Extra {i}")
        Quiz.objects.create(node=node, name="Quiz")
    calls = []

    def spy(user, course):
        calls.append(course.pk)
        return can_manage_course(user, course)

    monkeypatch.setattr("curriculum.serializers.can_manage_course", spy)
    assert _client(s, "teacher1").get(_roadmap_url(s, 1)).status_code == 200
    assert calls == [s.courses[1].pk]


# ── Explicit course assignment vs newly added batch courses ──────────────────

def test_new_course_added_to_batch_is_not_auto_assigned_to_existing_teacher(s):
    admin = _client(s, "admin")
    teacher = _client(s, "teacher1")
    new_course = Course.objects.create(organization=s.org, title="New Later Course", status="Published")
    new_node = Node.objects.create(module=Module.objects.create(course=new_course, title="M"), title="N")

    # Admin adds a new course to Batch 1 after teacher1 was already assigned to Batch 1.
    res = admin.patch(_batch_url(s, 1), {"courses": _pks(s, 1) + [new_course.pk]}, format="json")
    assert res.status_code == 200
    assert new_course in s.batches[1].courses.all()

    # Teacher1 does NOT automatically gain access to the newly added course.
    new_course_url = f"/api/organizations/{s.org.pk}/courses/{new_course.pk}/"
    assert not can_manage_course(s.users["teacher1"], new_course)
    assert teacher.get(f"{new_course_url}roadmap/").status_code == 403
    assert teacher.get(f"{new_course_url}modules/{new_node.module_id}/nodes/{new_node.pk}/").status_code == 403
    assert teacher.patch(new_course_url, {"title": "Hacked"}, format="json").status_code == 403

    # Course list for teacher1 excludes the newly added course.
    list_data = teacher.get(f"/api/organizations/{s.org.pk}/courses/").data
    items = list_data["results"] if isinstance(list_data, dict) else list_data
    course_ids = [c["id"] for c in items]
    assert s.courses[1].pk in course_ids
    assert new_course.pk not in course_ids

    # Once the admin manually assigns the new course to teacher1, access works.
    assign_res = admin.patch(
        f"/api/organizations/{s.org.pk}/staff/{s.members['teacher1'].pk}/",
        {"batches": [s.batches[1].pk], "assigned_courses": _pks(s, 1) + [new_course.pk]},
        format="json",
    )
    assert assign_res.status_code == 200
    assert can_manage_course(s.users["teacher1"], new_course)
    assert teacher.get(f"{new_course_url}roadmap/").status_code == 200


def test_teacher_assigned_specific_course_in_batch_cannot_access_other_batch_course(s):
    admin = _client(s, "admin")
    teacher = _client(s, "teacher1")
    extra_course = Course.objects.create(organization=s.org, title="Extra Batch Course", status="Published")
    s.batches[1].courses.add(extra_course)

    # Assign teacher1 to Batch 1 with ONLY Course 1.
    res = admin.patch(
        f"/api/organizations/{s.org.pk}/staff/{s.members['teacher1'].pk}/",
        {"batches": [s.batches[1].pk], "assigned_courses": [s.courses[1].pk]},
        format="json",
    )
    assert res.status_code == 200
    assert can_manage_course(s.users["teacher1"], s.courses[1])
    assert not can_manage_course(s.users["teacher1"], extra_course)
    assert teacher.get(f"/api/organizations/{s.org.pk}/courses/{extra_course.pk}/roadmap/").status_code == 403


def test_multi_org_user_roles_and_deletion_stay_isolated(s):
    org_b = Organization.objects.create(name="Org B", slug="org-b")
    student_role = Role.objects.get_or_create(name="student")[0]
    today = timezone.localdate()
    course_b = Course.objects.create(organization=org_b, title="Org B Course", status="Published")
    batch_b = Batch.objects.create(
        organization=org_b, name="Batch B",
        start_date=today - timedelta(days=1), end_date=today + timedelta(days=30),
    )
    batch_b.courses.add(course_b)

    # teacher1 in Scope Org is ONLY a student in Org B.
    member_b = OrganizationMember.objects.create(organization=org_b, user=s.users["teacher1"], role=student_role)
    BatchStudent.objects.create(batch=batch_b, student=member_b)

    dual_client = _client(s, "teacher1")
    # Has teacher rights on their assigned course in Scope Org.
    assert dual_client.get(_roadmap_url(s, 1)).status_code == 200
    # Has NO teacher/staff rights in Org B.
    assert dual_client.patch(f"/api/organizations/{org_b.pk}/courses/{course_b.pk}/", {"title": "Nope"}, format="json").status_code == 403
    assert dual_client.get(f"/api/organizations/{org_b.pk}/batches/").status_code == 403
    # Still has learner access in Org B.
    assert dual_client.get(f"/api/organizations/{org_b.pk}/courses/{course_b.pk}/roadmap/").status_code == 200

    # Removing them from Scope Org does NOT remove or deactivate them in Org B.
    del_res = _client(s, "admin").delete(f"/api/organizations/{s.org.pk}/staff/{s.members['teacher1'].pk}/")
    assert del_res.status_code == 204
    assert OrganizationMember.objects.filter(pk=member_b.pk, is_active=True, is_deleted=False).exists()
    assert User.objects.get(pk=s.users["teacher1"].pk).is_active is True
    assert dual_client.get(f"/api/organizations/{org_b.pk}/courses/{course_b.pk}/roadmap/").status_code == 200
